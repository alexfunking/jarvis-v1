package com.jarvis.app

import android.app.PendingIntent
import android.appwidget.AppWidgetManager
import android.appwidget.AppWidgetProvider
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.os.Bundle
import android.widget.RemoteViews
import androidx.work.ExistingPeriodicWorkPolicy
import androidx.work.ExistingWorkPolicy
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.PeriodicWorkRequestBuilder
import androidx.work.WorkManager
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.concurrent.TimeUnit

/**
 * The home-screen widget. Compact (about 4 x 2): the mark, which computer answers, the last reply. Large (about
 * 4 x 4 and taller): the reply in full and what waits for the user. It refreshes every 15 minutes (the least
 * Android allows), when its refresh button is tapped, and when the app saves a new sign-in. Tapping it opens Jarvis.
 * A push (roadmap step P3) will make it instant later.
 */
class JarvisWidget : AppWidgetProvider() {
    override fun onUpdate(context: Context, manager: AppWidgetManager, ids: IntArray) {
        render(context, cached(context), loading = cached(context) == null)
        schedule(context)
        fetchWhileAwake(context)
    }

    override fun onAppWidgetOptionsChanged(context: Context, manager: AppWidgetManager, id: Int, options: Bundle) {
        render(context, cached(context))
        super.onAppWidgetOptionsChanged(context, manager, id, options)
    }

    override fun onEnabled(context: Context) = schedule(context)

    override fun onDisabled(context: Context) {
        WorkManager.getInstance(context).cancelUniqueWork(PERIODIC)
    }

    override fun onReceive(context: Context, intent: Intent) {
        super.onReceive(context, intent)
        if (intent.action == ACTION_REFRESH) {
            render(context, cached(context), loading = true)  // the tap answers at once; the numbers follow
            fetchWhileAwake(context)
        }
    }

    /**
     * Fetch inside this broadcast, while Android keeps the app awake for it. A WorkManager job can run while
     * Samsung's battery manager has the app frozen without network, which showed OFFLINE although the computers
     * were up; `goAsync` gives the receiver about ten seconds, which the probe and the three calls fit in.
     */
    private fun fetchWhileAwake(context: Context) {
        val pending = goAsync()
        Thread {
            try {
                updateNow(context.applicationContext)
            } finally {
                pending.finish()
            }
        }.start()
    }

    companion object {
        const val ACTION_REFRESH = "com.jarvis.app.REFRESH"
        private const val PERIODIC = "jarvis-widget-periodic"
        private const val NOW = "jarvis-widget-now"
        private const val LARGE_FROM_DP = 170

        fun schedule(context: Context) {
            val request = PeriodicWorkRequestBuilder<WidgetWorker>(15, TimeUnit.MINUTES).build()
            WorkManager.getInstance(context).enqueueUniquePeriodicWork(PERIODIC, ExistingPeriodicWorkPolicy.KEEP, request)
        }

        /** Ask the computers, keep the answer, redraw. Runs on a background thread (network). */
        fun updateNow(context: Context) {
            val base = try {
                JarvisApi.fetch(context, cached(context))
            } catch (_: Exception) {
                (cached(context) ?: WidgetState()).copy(online = false, checkedAt = System.currentTimeMillis() / 1000)
            }
            // A newer build on a computer: said on the widget and, once per version, in a notification.
            val state = base.copy(update = try { AppUpdater.refresh(context) } catch (_: Exception) { "" })
            saveState(context, state)
            render(context, state)
        }

        /** Ask the computers later, through WorkManager. */
        fun refresh(context: Context) {
            WorkManager.getInstance(context)
                .enqueueUniqueWork(NOW, ExistingWorkPolicy.REPLACE, OneTimeWorkRequestBuilder<WidgetWorker>().build())
        }

        fun cached(context: Context): WidgetState? =
            context.getSharedPreferences("jarvis_widget", Context.MODE_PRIVATE).getString("state", null)
                ?.let { WidgetState.fromJson(it) }

        fun saveState(context: Context, state: WidgetState) {
            context.getSharedPreferences("jarvis_widget", Context.MODE_PRIVATE).edit().putString("state", state.toJson()).apply()
        }

        fun render(context: Context, state: WidgetState?, loading: Boolean = false) {
            val manager = AppWidgetManager.getInstance(context)
            val ids = manager.getAppWidgetIds(ComponentName(context, JarvisWidget::class.java))
            for (id in ids) {
                val height = manager.getAppWidgetOptions(id).getInt(AppWidgetManager.OPTION_APPWIDGET_MIN_HEIGHT, 0)
                val large = height >= LARGE_FROM_DP
                manager.updateAppWidget(id, views(context, state, loading, large))
            }
        }

        private fun views(context: Context, state: WidgetState?, loading: Boolean, large: Boolean): RemoteViews {
            val v = RemoteViews(context.packageName, if (large) R.layout.widget_jarvis_large else R.layout.widget_jarvis)
            val colors = Colors(context)
            val open = PendingIntent.getActivity(
                context, 0, Intent(context, MainActivity::class.java), PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
            )
            val again = PendingIntent.getBroadcast(
                context, 1, Intent(context, JarvisWidget::class.java).setAction(ACTION_REFRESH),
                PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
            )
            v.setOnClickPendingIntent(android.R.id.background, open)
            v.setOnClickPendingIntent(R.id.refresh, again)
            // The mark is the talk button; the large widget also has TALK, TYPE and CHATS, and the waiting list
            // opens the chats, where approvals and questions are answered.
            v.setOnClickPendingIntent(R.id.mark, action(context, MainActivity.ACTION_TALK))
            if (large) {
                v.setOnClickPendingIntent(R.id.act_talk, action(context, MainActivity.ACTION_TALK))
                v.setOnClickPendingIntent(R.id.act_type, action(context, MainActivity.ACTION_TYPE))
                v.setOnClickPendingIntent(R.id.act_chats, action(context, MainActivity.ACTION_CHATS))
                v.setOnClickPendingIntent(R.id.waiting_box, action(context, MainActivity.ACTION_CHATS))
            }

            val s = state ?: WidgetState()
            val status: String
            val dot: Int
            when {
                loading -> { status = context.getString(R.string.widget_checking); dot = R.drawable.dot_offline }
                s.checkedAt == 0L -> { status = context.getString(R.string.widget_checking); dot = R.drawable.dot_offline }
                !s.online -> { status = "OFFLINE · ${clock(s.checkedAt)}"; dot = R.drawable.dot_offline }
                !s.signedIn -> { status = "NOT PAIRED · ${s.computer}"; dot = R.drawable.dot_unpaired }
                else -> { status = "ONLINE · ${s.computer}"; dot = R.drawable.dot_online }
            }
            v.setTextViewText(R.id.status, status)
            v.setImageViewResource(R.id.dot, dot)
            v.setTextColor(R.id.status, if (s.online && s.signedIn && !loading) colors.amber else colors.muted)

            val label: String
            val reply: String
            when {
                s.online && !s.signedIn && s.checkedAt != 0L -> {
                    label = "SET UP"; reply = "Open Jarvis and enter a pairing code once. The widget then shows your replies."
                }
                s.reply.isNotBlank() -> {
                    label = if (s.replyAt > 0) "LAST REPLY · ${stamp(s.replyAt)}" else "LAST REPLY"; reply = s.reply
                }
                s.checkedAt == 0L -> { label = "LAST REPLY"; reply = "" }
                !s.online -> {
                    label = "CAN'T REACH JARVIS"
                    reply = "Neither computer answers the phone. Check Tailscale is on, and that Jarvis's battery use is Unrestricted."
                }
                else -> { label = "LAST REPLY"; reply = "No replies yet." }
            }
            v.setTextViewText(R.id.label, label)
            v.setTextViewText(R.id.reply, reply)
            v.setTextColor(R.id.reply, if (s.online || s.reply.isBlank()) colors.text else colors.muted)

            val badge = listOfNotNull(
                if (s.waiting > 0) "${s.waiting} WAITING" else null,
                if (s.update.isNotEmpty()) "UPDATE ${s.update}" else null,
            ).joinToString(" · ")
            if (badge.isNotEmpty()) {
                v.setTextViewText(R.id.badge, badge)
                v.setViewVisibility(R.id.badge, android.view.View.VISIBLE)
            } else {
                v.setViewVisibility(R.id.badge, android.view.View.GONE)
            }
            if (large) {
                val rows = listOf(R.id.waiting1, R.id.waiting2, R.id.waiting3)
                if (s.items.isEmpty()) {
                    v.setTextViewText(rows[0], if (s.online && s.signedIn) "Nothing waiting for you." else "—")
                    v.setTextColor(rows[0], colors.muted)
                } else {
                    v.setTextColor(rows[0], colors.warn)
                }
                rows.forEachIndexed { i, row -> if (i > 0 || s.items.isNotEmpty()) v.setTextViewText(row, s.items.getOrNull(i).orEmpty()) }
            }
            return v
        }

        /** Opens the app and does one thing there; the data URI keeps the three intents distinct. */
        private fun action(context: Context, name: String): PendingIntent = PendingIntent.getActivity(
            context, name.hashCode(),
            Intent(context, MainActivity::class.java).setData(android.net.Uri.parse("jarvis://widget/$name"))
                .putExtra(MainActivity.EXTRA_ACTION, name).addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
        )

        private fun clock(seconds: Long) = SimpleDateFormat("HH:mm", Locale.getDefault()).format(Date(seconds * 1000))

        /** HH:mm today, else "d MMM HH:mm". */
        private fun stamp(seconds: Long): String {
            val day = SimpleDateFormat("yyyyMMdd", Locale.getDefault())
            val at = Date(seconds * 1000)
            return if (day.format(at) == day.format(Date())) clock(seconds)
            else SimpleDateFormat("d MMM HH:mm", Locale.getDefault()).format(at)
        }
    }

    private class Colors(context: Context) {
        val amber = context.getColor(R.color.jv_amber)
        val muted = context.getColor(R.color.jv_muted)
        val text = context.getColor(R.color.jv_text)
        val warn = context.getColor(R.color.jv_warn)
    }
}
