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
import android.widget.EditText
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat

/**
 * Jarvis on the phone. The HUD page is served by the Brain on the desktop over Tailscale (HTTPS, tailnet only);
 * this app is its window: the page's own sign-in (a six-digit pairing code), its chat, approvals and questions
 * are all there. The native layer adds what a web page cannot: microphone permission as an app, and later the
 * push, the incoming-call screen and the assistant role (roadmap Phase U, step P).
 *
 * The WebView may load only the address the user set, over HTTPS; every other link opens in the browser.
 */
class MainActivity : AppCompatActivity() {
    private lateinit var web: WebView
    private var pendingMic: PermissionRequest? = null

    private val micPermission = registerForActivityResult(ActivityResultContracts.RequestPermission()) { granted ->
        val request = pendingMic
        pendingMic = null
        if (request != null) {
            if (granted) request.grant(arrayOf(PermissionRequest.RESOURCE_AUDIO_CAPTURE)) else request.deny()
        }
    }

    private val prefs get() = getSharedPreferences("jarvis", MODE_PRIVATE)
    private val address: String? get() = prefs.getString("address", null)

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
                if (request.isForMainFrame) showLoadError(error.description.toString())
            }
        }
        web.webChromeClient = object : WebChromeClient() {
            override fun onPermissionRequest(request: PermissionRequest) {
                val wantsMic = request.resources.contains(PermissionRequest.RESOURCE_AUDIO_CAPTURE)
                if (!wantsMic || !sameHost(request.origin)) {
                    request.deny()  // only the microphone, only for the Jarvis address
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
        val saved = address
        if (saved == null) askAddress() else web.loadUrl(saved)
    }

    private fun sameHost(uri: Uri): Boolean {
        val own = address?.let { Uri.parse(it) } ?: return false
        return uri.scheme == "https" && uri.host.equals(own.host, ignoreCase = true)
    }

    /** Where the Brain is. HTTPS only: Tailscale's own certificate, so there is no clear-text traffic. */
    private fun askAddress(error: String? = null) {
        val field = EditText(this).apply {
            setText(address ?: "https://desktop-1ebp0hu.tail275e68.ts.net")
            setSingleLine()
            setSelection(text.length)
        }
        AlertDialog.Builder(this)
            .setTitle("Jarvis address")
            .setMessage(error ?: "The Brain's HTTPS address on your tailnet.")
            .setView(field)
            .setCancelable(address != null)
            .setPositiveButton("Connect") { _, _ ->
                val typed = field.text.toString().trim().trimEnd('/')
                val uri = Uri.parse(typed)
                if (uri.scheme != "https" || uri.host.isNullOrEmpty()) {
                    askAddress("It must start with https:// and name the computer.")
                } else {
                    prefs.edit().putString("address", typed).apply()
                    web.loadUrl(typed)
                }
            }
            .show()
    }

    private fun showLoadError(reason: String) {
        AlertDialog.Builder(this)
            .setTitle("Cannot reach Jarvis")
            .setMessage("$reason\n\nIs the phone on Tailscale, and is the desktop on?")
            .setPositiveButton("Retry") { _, _ -> web.reload() }
            .setNeutralButton("Change address") { _, _ -> askAddress() }
            .setNegativeButton("Close", null)
            .show()
    }
}
