package com.jarvis.app

import android.Manifest
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.drawable.Icon
import android.net.Uri
import android.os.Build
import com.google.android.gms.tasks.Tasks
import com.google.firebase.FirebaseApp
import com.google.firebase.messaging.FirebaseMessaging
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL
import java.util.concurrent.TimeUnit

/**
 * Push, so the widget changes the moment something waits. When a request opens or is answered, the computer sends this
 * phone one Firebase message that says only "refresh" (push.py on the Brain); [PushService] then asks the computer, over
 * Tailscale, what waits, redraws the widget and shows a heads-up notification with the same buttons. What a request says
 * never goes through Google.
 *
 * This needs the user's own Firebase project: its google-services.json in android/app when the app is built. Without it
 * [configured] is false, nothing here runs, and the widget refreshes every 15 minutes as before.
 */
object Push {
    private const val PREFS = "jarvis_push"
    private const val CHANNEL = "requests"
    private const val NOTIFICATION_ID = 8
    private const val EXPIRES_MS = 10 * 60 * 1000L  // a question stops waiting after ten minutes

    fun configured(context: Context): Boolean = FirebaseApp.getApps(context).isNotEmpty()

    /** Tell every computer this phone is signed in to how to ping it. Blocking: call from a background thread. */
    fun register(context: Context): Int {
        if (!configured(context)) return 0
        val firebaseToken = try {
            Tasks.await(FirebaseMessaging.getInstance().token, 15, TimeUnit.SECONDS)
        } catch (_: Exception) {
            return 0
        }
        var registered = 0
        for (address in Addresses.list(context)) {
            val host = Uri.parse(address).host ?: continue
            val token = TokenStore.load(context, host) ?: continue
            val body = JSONObject().put("token", firebaseToken).put("name", Build.MODEL).toString()
            if (post("$address/api/push/register", token, body)) registered++
        }
        return registered
    }

    /**
     * Shows the first waiting request as a heads-up notification with its answers as buttons, or takes the
     * notification away when nothing waits (it was answered here, in the widget, in Telegram or on the computer).
     * A request already shown is updated quietly; only a new one makes a sound.
     */
    fun syncNotification(context: Context, state: WidgetState) {
        val manager = context.getSystemService(NotificationManager::class.java)
        val prefs = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
        val request = state.requests.firstOrNull()
        if (request == null || !state.online || !state.signedIn) {
            manager.cancel(NOTIFICATION_ID)
            prefs.edit().remove("shown").apply()
            return
        }
        if (Build.VERSION.SDK_INT >= 33 &&
            context.checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED
        ) return
        manager.createNotificationChannel(NotificationChannel(CHANNEL, "Jarvis requests", NotificationManager.IMPORTANCE_HIGH))
        val open = PendingIntent.getActivity(
            context, 3, Intent(context, MainActivity::class.java).putExtra(MainActivity.EXTRA_ACTION, MainActivity.ACTION_CHATS)
                .setData(Uri.parse("jarvis://widget/chats")).addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
        )
        val more = if (state.requests.size > 1) "  (${state.requests.size - 1} more waiting)" else ""
        val builder = Notification.Builder(context, CHANNEL)
            .setSmallIcon(R.drawable.ic_stat_jarvis)
            .setContentTitle(if (request.kind == "question") "Jarvis asks" else "Jarvis needs your approval")
            .setContentText(request.summary)
            .setStyle(Notification.BigTextStyle().bigText(request.summary + (if (request.detail.isNotEmpty()) "\n" + request.detail else "") + more))
            .setContentIntent(open)
            .setOnlyAlertOnce(prefs.getString("shown", "") == request.id)
            .setTimeoutAfter(EXPIRES_MS)
        for (choice in JarvisWidget.choicesFor(context, request).take(3)) {
            builder.addAction(Notification.Action.Builder(Icon.createWithResource(context, R.drawable.ic_stat_jarvis), choice.label, choice.intent).build())
        }
        manager.notify(NOTIFICATION_ID, builder.build())
        prefs.edit().putString("shown", request.id).apply()
    }

    private fun post(url: String, token: String, body: String): Boolean = try {
        val connection = URL(url).openConnection() as HttpURLConnection
        connection.requestMethod = "POST"
        connection.doOutput = true
        connection.connectTimeout = 4000
        connection.readTimeout = 8000
        connection.setRequestProperty("Authorization", "Bearer $token")
        connection.setRequestProperty("Content-Type", "application/json")
        connection.outputStream.use { it.write(body.toByteArray()) }
        val ok = connection.responseCode in 200..299
        connection.disconnect()
        ok
    } catch (_: Exception) {
        false
    }
}
