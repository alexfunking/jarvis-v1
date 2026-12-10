package com.jarvis.app

import com.google.firebase.messaging.FirebaseMessagingService
import com.google.firebase.messaging.RemoteMessage

/**
 * Receives the computer's "refresh" ping. Android runs this on a background thread and allows about ten seconds, which
 * the probe and the two calls in [JarvisWidget.updateNow] fit in: the computer says what waits (over Tailscale), the
 * widget turns into the request, and a heads-up notification offers the same buttons.
 */
class PushService : FirebaseMessagingService() {
    override fun onMessageReceived(message: RemoteMessage) {
        JarvisWidget.updateNow(applicationContext)
    }

    /** Firebase changed this phone's token: the computers must hear the new one. */
    override fun onNewToken(token: String) {
        val context = applicationContext
        Thread { try { Push.register(context) } catch (_: Exception) { } }.start()
    }
}
