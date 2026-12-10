package com.jarvis.app

import android.Manifest
import android.app.Activity
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.provider.Settings
import androidx.core.content.FileProvider
import org.json.JSONObject
import java.io.File
import java.net.HttpURLConnection
import java.net.URL
import java.security.MessageDigest

/** A newer build that one of the computers offers. */
data class Release(val address: String, val code: Long, val name: String, val size: Long, val sha256: String)

/**
 * Updates of this app from the computers, pulled by the phone: the Brain publishes the newest signed build
 * (`scripts\build_android.ps1 -Publish`, GET /api/app/version and /api/app/apk, behind the same sign-in the widget
 * uses). The app checks when it opens and from the widget's refresh, says so with a notification and on the widget,
 * downloads the file, checks its size and sha256 against what the computer recorded, and hands it to Android's own
 * installer. Android asks the user to confirm every install, once per update, and that cannot be skipped.
 * An update only installs over this app when it is signed with the same key, so every build uses one key.
 */
object AppUpdater {
    private const val PREFS = "jarvis_update"
    private const val APK_MIME = "application/vnd.android.package-archive"
    private const val CHANNEL = "updates"
    private const val NOTIFICATION_ID = 7
    private const val CHECK_EVERY_MS = 3 * 60 * 60 * 1000L

    fun installedCode(context: Context): Long =
        context.packageManager.getPackageInfo(context.packageName, 0).longVersionCode

    /** The newest build any computer offers, if it is newer than the installed one. */
    fun check(context: Context): Release? {
        val have = installedCode(context)
        for (address in Addresses.list(context)) {
            val host = Uri.parse(address).host ?: continue
            val token = TokenStore.load(context, host) ?: continue
            val body = get("$address/api/app/version", token) ?: continue
            val info = try { JSONObject(body) } catch (_: Exception) { continue }
            if (!info.optBoolean("available")) continue
            val code = info.optLong("versionCode")
            if (code > have) {
                return Release(address, code, info.optString("versionName"), info.optLong("size"), info.optString("sha256"))
            }
        }
        return null
    }

    /**
     * Called by the widget's worker: checks at most every three hours, notifies once per version, and returns the
     * version name to show on the widget ("" when the app is up to date).
     */
    fun refresh(context: Context): String {
        val prefs = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
        val now = System.currentTimeMillis()
        if (now - prefs.getLong("checked", 0) < CHECK_EVERY_MS) {
            val code = prefs.getLong("code", 0)
            return if (code > installedCode(context)) prefs.getString("name", "").orEmpty() else ""
        }
        val release = check(context)
        prefs.edit().putLong("checked", now).putLong("code", release?.code ?: 0).putString("name", release?.name ?: "").apply()
        if (release != null && prefs.getLong("notified", 0) < release.code) {
            notify(context, release)
            prefs.edit().putLong("notified", release.code).apply()
        }
        return release?.name.orEmpty()
    }

    /** Downloads the build to the app's private folder and verifies it; null when anything does not match. */
    fun download(context: Context, release: Release): File? {
        val host = Uri.parse(release.address).host ?: return null
        val token = TokenStore.load(context, host) ?: return null
        val folder = File(context.filesDir, "updates").apply { mkdirs() }
        val part = File(folder, "jarvis.apk.part")
        val target = File(folder, "jarvis.apk")
        part.delete()
        target.delete()
        return try {
            val connection = URL("${release.address}/api/app/apk").openConnection() as HttpURLConnection
            connection.connectTimeout = 5000
            connection.readTimeout = 30000
            connection.setRequestProperty("Authorization", "Bearer $token")
            if (connection.responseCode != 200) return null
            val digest = MessageDigest.getInstance("SHA-256")
            connection.inputStream.use { input ->
                part.outputStream().use { output ->
                    val buffer = ByteArray(64 * 1024)
                    while (true) {
                        val read = input.read(buffer)
                        if (read < 0) break
                        output.write(buffer, 0, read)
                        digest.update(buffer, 0, read)
                    }
                }
            }
            connection.disconnect()
            val hash = digest.digest().joinToString("") { "%02x".format(it) }
            if (part.length() != release.size || hash != release.sha256.lowercase()) {
                part.delete()
                return null
            }
            if (part.renameTo(target)) target else null
        } catch (_: Exception) {
            part.delete()
            null
        }
    }

    /** Opens Android's installer. False when this app is not yet allowed to install: the settings screen opens. */
    fun install(activity: Activity, file: File): Boolean {
        if (!activity.packageManager.canRequestPackageInstalls()) {
            activity.startActivity(
                Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES, Uri.parse("package:${activity.packageName}")),
            )
            return false
        }
        val uri = FileProvider.getUriForFile(activity, "${activity.packageName}.files", file)
        activity.startActivity(
            Intent(Intent.ACTION_VIEW).setDataAndType(uri, APK_MIME).addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION),
        )
        return true
    }

    private fun notify(context: Context, release: Release) {
        if (Build.VERSION.SDK_INT >= 33 &&
            context.checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED
        ) return
        val manager = context.getSystemService(NotificationManager::class.java)
        manager.createNotificationChannel(NotificationChannel(CHANNEL, "App updates", NotificationManager.IMPORTANCE_DEFAULT))
        val open = PendingIntent.getActivity(
            context, 2, Intent(context, MainActivity::class.java).putExtra("update", true).addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
        )
        manager.notify(
            NOTIFICATION_ID,
            Notification.Builder(context, CHANNEL).setSmallIcon(R.drawable.ic_stat_jarvis)
                .setContentTitle("Jarvis ${release.name} is ready").setContentText("Tap to install the update.")
                .setContentIntent(open).setAutoCancel(true).build(),
        )
    }

    private fun get(url: String, token: String): String? = try {
        val connection = URL(url).openConnection() as HttpURLConnection
        connection.connectTimeout = 4000
        connection.readTimeout = 8000
        connection.setRequestProperty("Authorization", "Bearer $token")
        val body = if (connection.responseCode == 200) connection.inputStream.bufferedReader().use { it.readText() } else null
        connection.disconnect()
        body
    } catch (_: Exception) {
        null
    }
}
