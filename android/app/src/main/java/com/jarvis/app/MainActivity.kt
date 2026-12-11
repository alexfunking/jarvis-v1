package com.jarvis.app

import android.Manifest
import android.annotation.SuppressLint
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Bundle
import android.webkit.PermissionRequest
import android.webkit.WebChromeClient
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.view.Gravity
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.TextView
import android.widget.Toast
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import org.json.JSONTokener
import java.net.HttpURLConnection
import java.net.URL
import kotlin.concurrent.thread

/**
 * Jarvis on the phone. The HUD page is served by a Brain over Tailscale (HTTPS, tailnet only); this app is its
 * window: the page's own sign-in (a six-digit pairing code), its chat, approvals and questions are all there.
 * The native layer adds what a web page cannot: microphone permission as an app, and later the push, the
 * incoming-call screen and the assistant role (roadmap Phase U, step P).
 *
 * Two computers each run a full Jarvis: the laptop first, then the desktop. The app uses the first one that
 * answers and moves to the other when it stops. Each has its own sign-in, so the first time on each one asks
 * for a pairing code. No paid cloud keys: without a computer there is no Jarvis.
 *
 * The WebView may load only those addresses, over HTTPS; every other link opens in the browser.
 */
class MainActivity : AppCompatActivity() {
    private lateinit var web: WebView
    private var pendingMic: PermissionRequest? = null
    private var current: String? = null
    private var signingOut: String? = null  // a computer whose sign-in is removed when its page has loaded
    private var offered = 0L  // the version code already offered in this run
    private var pageReady = false
    private var pendingAction: String? = null  // TALK, TYPE or CHATS from the widget, run once the page is up

    private val notificationPermission = registerForActivityResult(ActivityResultContracts.RequestPermission()) { }

    private val micPermission = registerForActivityResult(ActivityResultContracts.RequestPermission()) { granted ->
        val request = pendingMic
        pendingMic = null
        if (request != null) {
            if (granted) request.grant(arrayOf(PermissionRequest.RESOURCE_AUDIO_CAPTURE)) else request.deny()
        }
    }

    private val prefs get() = getSharedPreferences("jarvis", MODE_PRIVATE)

    /** In order of preference: the desktop (the main computer), then the laptop. One address per line in the settings. */
    private val addresses: List<String>
        get() = Addresses.list(this)

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        web = WebView(this)
        setContentView(web)
        web.settings.apply {
            javaScriptEnabled = true
            domStorageEnabled = true  // the page keeps its sign-in in localStorage
            mediaPlaybackRequiresUserGesture = false  // spoken answers start without a tap
            allowFileAccess = false
            allowContentAccess = false
            mixedContentMode = WebSettings.MIXED_CONTENT_NEVER_ALLOW
        }
        web.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean {
                if (sameHost(request.url)) return false
                startActivity(Intent(Intent.ACTION_VIEW, request.url))  // anything else opens outside the app
                return true
            }

            override fun onReceivedError(view: WebView, request: WebResourceRequest, error: WebResourceError) {
                if (request.isForMainFrame) connect(error.description.toString(), skip = current)
            }

            override fun onPageFinished(view: WebView, url: String) {
                val leaving = signingOut
                if (leaving != null && Uri.parse(url).host.equals(Uri.parse(leaving).host, ignoreCase = true)) {
                    signingOut = null
                    // Remove the page's own copy of the sign-in, then reload: the computer shows its sign-in screen.
                    web.evaluateJavascript("(function(){try{localStorage.removeItem('jarvis-token')}catch(e){}})()") { web.reload() }
                    return
                }
                saveToken()
                pageReady = true
                web.postDelayed({ runPending() }, 900)  // the page's own script sets up its buttons first
            }
        }
        web.webChromeClient = object : WebChromeClient() {
            override fun onPermissionRequest(request: PermissionRequest) {
                val wantsMic = request.resources.contains(PermissionRequest.RESOURCE_AUDIO_CAPTURE)
                if (!wantsMic || !sameHost(request.origin)) {
                    request.deny()  // only the microphone, only for a Jarvis address
                    return
                }
                if (ContextCompat.checkSelfPermission(this@MainActivity, Manifest.permission.RECORD_AUDIO)
                    == PackageManager.PERMISSION_GRANTED
                ) {
                    request.grant(arrayOf(PermissionRequest.RESOURCE_AUDIO_CAPTURE))
                } else {
                    pendingMic = request
                    micPermission.launch(Manifest.permission.RECORD_AUDIO)
                }
            }
        }
        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                if (web.canGoBack()) web.goBack() else finish()
            }
        })
        pendingAction = intent.getStringExtra(EXTRA_ACTION)
        val density = resources.displayMetrics.density
        val computers = TextView(this).apply {
            text = "COMPUTERS"
            textSize = 10f
            setTextColor(0xFFCFA65A.toInt())
            setBackgroundResource(R.drawable.action_bg)
            setPadding((10 * density).toInt(), (6 * density).toInt(), (10 * density).toInt(), (6 * density).toInt())
            setOnClickListener { askComputers() }
        }
        addContentView(computers, FrameLayout.LayoutParams(FrameLayout.LayoutParams.WRAP_CONTENT,
            FrameLayout.LayoutParams.WRAP_CONTENT, Gravity.TOP or Gravity.END).apply {
            topMargin = (36 * density).toInt()
            marginEnd = (8 * density).toInt()
        })
        connect()
    }

    private fun hostOf(address: String) = Uri.parse(address).host.orEmpty()

    private fun signedIn(address: String) = TokenStore.load(this, hostOf(address)) != null

    /** The computers, each shown as signed in or not: open one to sign this phone in to it, or sign out of one. */
    private fun askComputers() {
        val list = addresses
        val labels = list.map { Addresses.name(it) + if (signedIn(it)) "  ·  signed in" else "  ·  not signed in" }
        AlertDialog.Builder(this)
            .setTitle("Computers")
            .setMessage("Open a computer that is not signed in to get its sign-in screen: on a computer that is signed in, PAIR makes the code.")
            .setItems(labels.toTypedArray()) { _, which -> openComputer(list[which]) }
            .setNeutralButton("Sign out…") { _, _ -> askSignOut() }
            .setNegativeButton("Close", null)
            .show()
    }

    /** Opens one computer's page directly, so its own sign-in can be entered there. */
    private fun openComputer(address: String) {
        current = address
        web.loadUrl(address)
    }

    private fun askSignOut() {
        val paired = addresses.filter { signedIn(it) }
        if (paired.isEmpty()) {
            Toast.makeText(this, "This phone is not signed in to any computer.", Toast.LENGTH_LONG).show()
            return
        }
        AlertDialog.Builder(this)
            .setTitle("Sign out of which computer?")
            .setMessage("This phone forgets that computer's sign-in. Pair it again with a code to use it.")
            .setItems(paired.map { Addresses.name(it) }.toTypedArray()) { _, which -> signOut(paired[which]) }
            .setNegativeButton("Cancel", null)
            .show()
    }

    private fun signOut(address: String) {
        TokenStore.forget(this, hostOf(address))
        JarvisWidget.refresh(this)
        signingOut = address
        openComputer(address)  // its page clears the sign-in it keeps, then shows the sign-in screen
    }

    /** What the widget asked for, done in the page: start the mic, a new chat with the keyboard, or the chats. */
    private fun runPending() {
        val action = pendingAction ?: return
        if (!pageReady) return
        pendingAction = null
        val script = when (action) {
            ACTION_TALK -> "document.getElementById('mic') && document.getElementById('mic').click()"
            ACTION_TYPE -> "window.jarvisNewChat && window.jarvisNewChat()"
            ACTION_CHATS -> "(function(){var h=document.getElementById('hud');" +
                "if(h&&!h.classList.contains('work')){var m=document.getElementById('mode');if(m)m.click();}})()"
            else -> return
        }
        web.evaluateJavascript(script, null)
        if (action == ACTION_TYPE) {
            web.requestFocus()
            (getSystemService(INPUT_METHOD_SERVICE) as android.view.inputmethod.InputMethodManager)
                .showSoftInput(web, android.view.inputmethod.InputMethodManager.SHOW_IMPLICIT)
        }
    }

    /**
     * The page signs in with a pairing code and keeps its token in the WebView. Copy it, encrypted, so the home
     * widget can ask the same computer. Checked when a page finishes, every few seconds while the app is in front
     * (the code is entered without a reload), and when the app leaves the screen. A new token refreshes the widget.
     */
    private fun saveToken() {
        val host = current?.let { Uri.parse(it).host } ?: return
        web.evaluateJavascript("(function(){try{return localStorage.getItem('jarvis-token')||''}catch(e){return ''}})()") { raw ->
            val token = try { JSONTokener(raw).nextValue() as? String } catch (_: Exception) { null }
            if (!token.isNullOrEmpty() && token != TokenStore.load(this, host)) {
                TokenStore.save(this, host, token)
                JarvisWidget.refresh(this)
            }
        }
    }

    private val capture = object : Runnable {
        override fun run() {
            saveToken()
            web.postDelayed(this, 5000)
        }
    }

    override fun onResume() {
        super.onResume()
        web.postDelayed(capture, 2000)
        askNotifications()
        offerUpdate()
        val app = applicationContext
        thread { try { Push.register(app) } catch (_: Exception) { } }  // so the computers can ping this phone
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        if (intent.getBooleanExtra("update", false)) offered = 0  // the notification was tapped: offer it again
        intent.getStringExtra(EXTRA_ACTION)?.let {
            pendingAction = it
            runPending()  // the page is already up when the app was open in the background
        }
    }

    /** Once, so a new version can say so in a notification (Android 13 and later ask for it). */
    private fun askNotifications() {
        if (android.os.Build.VERSION.SDK_INT < 33 || prefs.getBoolean("asked_notifications", false)) return
        prefs.edit().putBoolean("asked_notifications", true).apply()
        if (ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
            notificationPermission.launch(Manifest.permission.POST_NOTIFICATIONS)
        }
    }

    /** A newer build on a computer? Say so once per version, and install it when the user agrees. */
    private fun offerUpdate() {
        thread {
            val release = try { AppUpdater.check(this) } catch (_: Exception) { null }
            runOnUiThread {
                if (release == null || release.code == offered || isFinishing) return@runOnUiThread
                offered = release.code
                AlertDialog.Builder(this)
                    .setTitle("Jarvis ${release.name} is ready")
                    .setMessage("A newer version of the app is on your computer. Install it now? Android will ask you to confirm.")
                    .setPositiveButton("Install") { _, _ -> installUpdate(release) }
                    .setNegativeButton("Later", null)
                    .show()
            }
        }
    }

    private fun installUpdate(release: Release) {
        val waiting = AlertDialog.Builder(this).setTitle("Updating Jarvis").setMessage("Downloading ${release.name}…")
            .setCancelable(false).show()
        thread {
            val file = try { AppUpdater.download(this, release) } catch (_: Exception) { null }
            runOnUiThread {
                waiting.dismiss()
                when {
                    file == null -> AlertDialog.Builder(this).setTitle("Update failed")
                        .setMessage("The download did not arrive complete, or does not match what the computer published. Nothing was installed.")
                        .setPositiveButton("OK", null).show()
                    !AppUpdater.install(this, file) -> offered = 0  // the settings screen opened; offer again when back
                }
            }
        }
    }

    override fun onPause() {
        super.onPause()
        web.removeCallbacks(capture)
        saveToken()
        // What was just read or answered shows on the widget: fetched now, while the app is still awake.
        val context = applicationContext
        thread { JarvisWidget.updateNow(context) }
    }

    /** Opens the first computer that answers; `skip` is the one that just failed. */
    private fun connect(reason: String? = null, skip: String? = null) {
        thread {
            val up = addresses.filter { it != skip }.firstOrNull { answers(it) }
            runOnUiThread {
                if (up != null) {
                    current = up
                    web.loadUrl(up)
                } else {
                    showLoadError(reason ?: "Neither the laptop nor the desktop answers.")
                }
            }
        }
    }

    /** Is the Brain there? Without the token it answers 401, which counts: it is up. */
    private fun answers(address: String): Boolean = try {
        val connection = URL("$address/api/role").openConnection() as HttpURLConnection
        connection.connectTimeout = 3000
        connection.readTimeout = 3000
        val code = connection.responseCode
        connection.disconnect()
        code in 200..499
    } catch (_: Exception) {
        false
    }

    private fun sameHost(uri: Uri): Boolean =
        uri.scheme == "https" && addresses.any { Uri.parse(it).host.equals(uri.host, ignoreCase = true) }

    private fun parse(text: String): List<String> =
        text.lines().map { it.trim().trimEnd('/') }.filter { it.isNotEmpty() }

    /** The computers, one HTTPS address per line; the first is tried first. */
    private fun askAddresses(error: String? = null) {
        val field = EditText(this).apply {
            setText(addresses.joinToString(LINE))
            setSelection(text.length)
        }
        AlertDialog.Builder(this)
            .setTitle("Jarvis computers")
            .setMessage(error ?: "One HTTPS address per line: the first that answers is used (the desktop first, then the laptop).")
            .setView(field)
            .setPositiveButton("Save") { _, _ ->
                val lines = parse(field.text.toString())
                val bad = lines.any { Uri.parse(it).let { u -> u.scheme != "https" || u.host.isNullOrEmpty() } }
                if (lines.isEmpty() || bad) {
                    askAddresses("Each line must start with https:// and name a computer.")
                } else {
                    prefs.edit().putString("addresses", lines.joinToString(LINE)).apply()
                    connect()
                }
            }
            .setNegativeButton("Cancel", null)
            .show()
    }

    /** Opens the Tailscale app, so its switch can be turned on. The app cannot switch another app's VPN itself. */
    private fun openTailscale() {
        val intent = packageManager.getLaunchIntentForPackage("com.tailscale.ipn")
        if (intent != null) {
            startActivity(intent)
        } else {
            AlertDialog.Builder(this).setTitle("Tailscale is not installed")
                .setMessage("Install the Tailscale app and sign in, then try again.").setPositiveButton("OK", null).show()
        }
    }

    private fun showLoadError(reason: String) {
        AlertDialog.Builder(this)
            .setTitle("Cannot reach Jarvis")
            .setMessage(
                reason + LINE + LINE + "Is the phone on Tailscale, and is the laptop or the desktop on?" + LINE + LINE +
                    "Tip: turn on Always-on VPN for Tailscale in Android's VPN settings, and it is already connected next time.",
            )
            .setPositiveButton("Retry") { _, _ -> connect() }
            .setNeutralButton("Change addresses") { _, _ -> askAddresses() }
            .setNegativeButton("Open Tailscale") { _, _ -> openTailscale() }
            .show()
    }

    companion object {
        const val EXTRA_ACTION = "action"
        const val ACTION_TALK = "talk"
        const val ACTION_TYPE = "type"
        const val ACTION_CHATS = "chats"
        private const val LINE = "\n"
        val DEFAULT_ADDRESSES = listOf(
            "https://desktop-1ebp0hu.tail275e68.ts.net",  // the desktop: the main computer, used whenever it is on
            "https://alex-computer.tail275e68.ts.net",  // the laptop: answers when the desktop is off
        )
        /** The order before 0.7.0 (laptop first): a saved list equal to it is read as the default. */
        val OLD_DEFAULT_ADDRESSES = DEFAULT_ADDRESSES.reversed()
    }
}
