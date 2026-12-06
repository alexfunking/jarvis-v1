//! Jarvis as a Windows app (Worker Plan, stage App).
//!
//! The window shows the HUD that the local Brain serves (http://127.0.0.1:<port>/), signed in with the token
//! from the Jarvis checkout's .env, so the page and its code stay one for the app, the browser and the phone.
//! Around it the app adds what a web page cannot: a tray icon (closing the window only hides it), a global
//! shortcut (Ctrl+Alt+J) that opens a small ask box over any window, starting the Brain when it is down,
//! Windows notifications for the HUD, start with Windows, and one instance only.
//!
//! The checkout is `JARVIS_REPO`, else `%USERPROFILE%\PycharmProjects\jarvis`.

use std::io::{Read, Write};
use std::net::TcpStream;
use std::path::PathBuf;
use std::time::{Duration, Instant};

use tauri::menu::{CheckMenuItem, Menu, MenuItem, PredefinedMenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{AppHandle, Manager, WebviewWindow, WindowEvent};
use tauri_plugin_autostart::{MacosLauncher, ManagerExt};
use tauri_plugin_global_shortcut::{Code, GlobalShortcutExt, Modifiers, Shortcut, ShortcutState};

const HIDDEN_ARG: &str = "--hidden"; // given by the Windows start entry: start in the tray
const BRAIN_START_SECONDS: u64 = 90;
const KEEP_ALIVE_SECONDS: u64 = 10;
const RESTART_AFTER_FAILS: u32 = 6; // about a minute down after the gentle start

/// The Jarvis checkout this app belongs to.
fn repo() -> PathBuf {
    if let Ok(path) = std::env::var("JARVIS_REPO") {
        return PathBuf::from(path);
    }
    let home = std::env::var("USERPROFILE").unwrap_or_else(|_| ".".into());
    PathBuf::from(home).join("PycharmProjects").join("jarvis")
}

/// One value from the checkout's .env (the file stays on this computer; nothing here prints it).
fn env_value(key: &str) -> Option<String> {
    let text = std::fs::read_to_string(repo().join(".env")).ok()?;
    text.lines().find_map(|line| {
        let (k, v) = line.split_once('=')?;
        (k.trim() == key).then(|| v.trim().trim_matches(|c| c == '"' || c == '\'').to_string())
    })
}

fn port() -> u16 {
    env_value("JARVIS_PORT").and_then(|p| p.parse().ok()).unwrap_or(8700)
}

/// The Brain answers /api/role with 401 without a token: then it is up.
fn brain_up(port: u16) -> bool {
    let Ok(mut stream) = TcpStream::connect_timeout(&([127, 0, 0, 1], port).into(), Duration::from_secs(2)) else {
        return false;
    };
    let _ = stream.set_read_timeout(Some(Duration::from_secs(3)));
    if stream.write_all(b"GET /api/role HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n").is_err() {
        return false;
    }
    let mut head = [0u8; 32];
    let n = stream.read(&mut head).unwrap_or(0);
    String::from_utf8_lossy(&head[..n]).contains(" 401 ")
}

fn hidden(command: &mut std::process::Command) -> &mut std::process::Command {
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        command.creation_flags(0x0800_0000); // CREATE_NO_WINDOW
    }
    command
}

/// Start the Brain gently: run its logon task (`Jarvis Brain`) if it is not running, stopping nothing. If the task
/// is missing, the Jarvis shortcut's script registers and starts it (scripts\open_jarvis.ps1 -NoOpen).
fn start_brain() {
    let ran = hidden(std::process::Command::new("schtasks.exe").args(["/Run", "/TN", "Jarvis Brain"]))
        .output()
        .map(|o| o.status.success())
        .unwrap_or(false);
    if !ran {
        let script = repo().join("scripts").join("open_jarvis.ps1");
        let _ = hidden(
            std::process::Command::new("powershell.exe")
                .args(["-NoProfile", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden", "-File"])
                .arg(script)
                .arg("-NoOpen"),
        )
        .spawn();
    }
}

/// A Brain that runs but does not answer: stop it cleanly and start it again (scripts\restart_brain.ps1).
fn restart_brain() {
    let script = repo().join("scripts").join("restart_brain.ps1");
    let _ = hidden(
        std::process::Command::new("powershell.exe")
            .args(["-NoProfile", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden", "-File"])
            .arg(script),
    )
    .spawn();
}

/// While the app runs, the Brain stays up: checked every KEEP_ALIVE_SECONDS; down twice in a row starts it
/// (gently), still down after RESTART_AFTER_FAILS checks restarts it, and the HUD reloads once it answers again.
fn keep_brain_alive(app: AppHandle) {
    std::thread::spawn(move || {
        let port = port();
        let mut fails = 0u32;
        loop {
            if brain_up(port) {
                if fails >= 2 {
                    in_hud(&app, "window.jarvisBrainBack && window.jarvisBrainBack()");
                }
                fails = 0;
            } else {
                fails += 1;
                if fails == 2 {
                    start_brain();
                } else if fails == RESTART_AFTER_FAILS {
                    restart_brain();
                } else if fails > RESTART_AFTER_FAILS && fails % 30 == 0 {
                    start_brain(); // keep trying, quietly, every five minutes
                }
            }
            std::thread::sleep(Duration::from_secs(KEEP_ALIVE_SECONDS));
        }
    });
}

/// The HUD's address, signed in: makes sure the Brain is up first (up to BRAIN_START_SECONDS).
#[tauri::command]
async fn brain_url() -> Result<String, String> {
    tauri::async_runtime::spawn_blocking(|| {
        let port = port();
        if !brain_up(port) {
            start_brain();
            let deadline = Instant::now() + Duration::from_secs(BRAIN_START_SECONDS);
            while !brain_up(port) {
                if Instant::now() > deadline {
                    return Err(format!("The Brain did not start. See {}", repo().join("data").join("brain.log").display()));
                }
                std::thread::sleep(Duration::from_millis(700));
            }
        }
        let token = env_value("JARVIS_TOKEN").ok_or("No JARVIS_TOKEN in the Jarvis .env")?;
        Ok(format!("http://127.0.0.1:{port}/#token={}", encode(&token)))
    })
    .await
    .map_err(|e| e.to_string())?
}

/// Percent-encoding for the token in the address fragment.
fn encode(text: &str) -> String {
    text.bytes()
        .map(|b| match b {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'-' | b'_' | b'.' | b'~' => (b as char).to_string(),
            _ => format!("%{b:02X}"),
        })
        .collect()
}

fn main_window(app: &AppHandle) -> Option<WebviewWindow> {
    app.get_webview_window("main")
}

fn show_main(app: &AppHandle) {
    if let Some(window) = main_window(app) {
        let _ = window.unminimize();
        let _ = window.show();
        let _ = window.set_focus();
    }
}

/// Run a line of script in the HUD, if it has loaded (the start page ignores it).
fn in_hud(app: &AppHandle, script: &str) {
    if let Some(window) = main_window(app) {
        let _ = window.eval(script);
    }
}

fn toggle_quick(app: &AppHandle) {
    let Some(quick) = app.get_webview_window("quick") else { return };
    if quick.is_visible().unwrap_or(false) {
        let _ = quick.hide();
        return;
    }
    let _ = quick.center();
    let _ = quick.show();
    let _ = quick.set_focus();
    let _ = quick.eval("window.openQuick && window.openQuick()");
}

/// From the ask box: the question goes to the HUD, in a new chat, and the window comes forward.
#[tauri::command]
fn ask_from_quick(app: AppHandle, text: String) {
    if let Some(quick) = app.get_webview_window("quick") {
        let _ = quick.hide();
    }
    show_main(&app);
    let quoted = serde_json::to_string(&text).unwrap_or_else(|_| "\"\"".into());
    in_hud(&app, &format!("window.jarvisAsk && window.jarvisAsk({quoted}, true)"));
}

#[tauri::command]
fn hide_quick(app: AppHandle) {
    if let Some(quick) = app.get_webview_window("quick") {
        let _ = quick.hide();
    }
}

fn build_tray(app: &AppHandle) -> tauri::Result<()> {
    let open = MenuItem::with_id(app, "open", "Open Jarvis", true, None::<&str>)?;
    let ask = MenuItem::with_id(app, "ask", "Ask… (Ctrl+Alt+J)", true, None::<&str>)?;
    let new_chat = MenuItem::with_id(app, "new", "New chat", true, None::<&str>)?;
    let restart = MenuItem::with_id(app, "restart", "Restart the Brain", true, None::<&str>)?;
    let autostart_on = app.autolaunch().is_enabled().unwrap_or(false);
    let autostart = CheckMenuItem::with_id(app, "autostart", "Start with Windows", true, autostart_on, None::<&str>)?;
    let quit = MenuItem::with_id(app, "quit", "Quit", true, None::<&str>)?;
    let line = PredefinedMenuItem::separator(app)?;
    let line2 = PredefinedMenuItem::separator(app)?;
    let menu = Menu::with_items(app, &[&open, &ask, &new_chat, &line, &restart, &autostart, &line2, &quit])?;
    let toggle = autostart.clone();
    TrayIconBuilder::with_id("jarvis")
        .icon(app.default_window_icon().cloned().expect("the app has an icon"))
        .tooltip("Jarvis")
        .menu(&menu)
        .show_menu_on_left_click(false)
        .on_menu_event(move |app, event| match event.id().as_ref() {
            "open" => show_main(app),
            "ask" => toggle_quick(app),
            "new" => {
                show_main(app);
                in_hud(app, "window.jarvisNewChat && window.jarvisNewChat()");
            }
            "restart" => restart_brain(),
            "autostart" => {
                let launcher = app.autolaunch();
                let on = launcher.is_enabled().unwrap_or(false);
                let _ = if on { launcher.disable() } else { launcher.enable() };
                let _ = toggle.set_checked(launcher.is_enabled().unwrap_or(false));
            }
            "quit" => app.exit(0),
            _ => {}
        })
        .on_tray_icon_event(|tray, event| {
            if let TrayIconEvent::Click { button: MouseButton::Left, button_state: MouseButtonState::Up, .. } = event {
                show_main(tray.app_handle());
            }
        })
        .build(app)?;
    Ok(())
}

pub fn run() {
    let shortcut = Shortcut::new(Some(Modifiers::CONTROL | Modifiers::ALT), Code::KeyJ);
    tauri::Builder::default()
        // First: a second start only brings the running app forward.
        .plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| show_main(app)))
        .plugin(tauri_plugin_notification::init())
        .plugin(tauri_plugin_autostart::init(MacosLauncher::LaunchAgent, Some(vec![HIDDEN_ARG])))
        .plugin(
            tauri_plugin_global_shortcut::Builder::new()
                .with_handler(move |app, pressed, event| {
                    if pressed == &shortcut && event.state() == ShortcutState::Pressed {
                        toggle_quick(app);
                    }
                })
                .build(),
        )
        .invoke_handler(tauri::generate_handler![brain_url, ask_from_quick, hide_quick])
        .setup(move |app| {
            // The Brain starts the moment Jarvis opens, while the window is still loading, and stays up.
            std::thread::spawn(|| {
                if !brain_up(port()) {
                    start_brain();
                }
            });
            keep_brain_alive(app.handle().clone());
            build_tray(app.handle())?;
            if let Err(e) = app.global_shortcut().register(shortcut) {
                eprintln!("Ctrl+Alt+J is taken by another app: {e}");
            }
            if std::env::args().any(|a| a == HIDDEN_ARG) {
                if let Some(window) = main_window(app.handle()) {
                    let _ = window.hide();
                }
            }
            Ok(())
        })
        .on_window_event(|window, event| match event {
            // Closing the main window keeps Jarvis in the tray; Quit in the tray menu ends it.
            WindowEvent::CloseRequested { api, .. } if window.label() == "main" => {
                api.prevent_close();
                let _ = window.hide();
            }
            // The ask box goes away when you click elsewhere.
            WindowEvent::Focused(false) if window.label() == "quick" => {
                let _ = window.hide();
            }
            _ => {}
        })
        .run(tauri::generate_context!())
        .expect("Jarvis could not start");
}
