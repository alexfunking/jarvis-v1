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
        if (intent.action == ACTION_DECIDE) decideFromWidget(context, intent)
    }

    /** A request answered from the home screen: it leaves the widget at once, the answer travels, then a refresh. */
    private fun decideFromWidget(context: Context, intent: Intent) {
        val id = intent.getStringExtra("id") ?: return
        val approve = intent.getBooleanExtra("approve", false)
        val answer = intent.getStringExtra("answer").orEmpty()
        val app = context.applicationContext
        val before = cached(app)
        if (before != null) {
            val left = before.requests.filter { it.id != id }
            val shown = before.copy(requests = left, waiting = left.size, items = before.items.drop(1))
            saveState(app, shown)
            render(app, shown)
        }
        val pending = goAsync()
        Thread {
            try {
                val holder = before?.requests?.firstOrNull { it.id == id }?.address?.ifEmpty { null } ?: before?.address.orEmpty()
                val sent = JarvisApi.decide(app, holder, id, approve, answer)
                if (!sent) {
                    android.os.Handler(android.os.Looper.getMainLooper()).post {
                        android.widget.Toast.makeText(
                            app, "Could not reach the computer. The request is still waiting.", android.widget.Toast.LENGTH_LONG,
                        ).show()
                    }
                }
                updateNow(app)  // the truth: a request that did not go through comes back
            } finally {
                pending.finish()
            }
        }.start()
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
        const val ACTION_DECIDE = "com.jarvis.app.DECIDE"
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
            // The same request as a heads-up notification with its buttons (or the notification taken away).
            try { Push.syncNotification(context, state) } catch (_: Exception) { }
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
            val first = state ?: WidgetState()
            // Something waits for the user: everything under the logo becomes the request and its buttons.
            if (first.online && first.signedIn && first.requests.isNotEmpty()) return requestViews(context, first, large)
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

        internal class Choice(val label: String, val style: Int, val intent: PendingIntent)

        private const val PRIMARY = 0
        private const val NEUTRAL = 1
        private const val DANGER = 2
        private const val MUTED = 3

        /** The request on top, its answers as buttons. Approvals and questions are answered right here. */
        private fun requestViews(context: Context, s: WidgetState, large: Boolean): RemoteViews {
            val v = RemoteViews(context.packageName, if (large) R.layout.widget_request_large else R.layout.widget_request)
            val colors = Colors(context)
            val request = s.requests.first()
            v.setOnClickPendingIntent(android.R.id.background, action(context, MainActivity.ACTION_CHATS))
            v.setOnClickPendingIntent(R.id.mark, action(context, MainActivity.ACTION_TALK))
            val choices = choicesFor(context, request)
            val slots = listOf(R.id.btn1, R.id.btn2, R.id.btn3, R.id.btn4)
            val shown = if (large) choices.take(4) else choices.take(2)
            slots.forEachIndexed { i, id ->
                val choice = shown.getOrNull(i)
                if (choice == null) {
                    if (large || i >= 2) v.setViewVisibility(id, android.view.View.GONE)
                    return@forEachIndexed
                }
                v.setViewVisibility(id, android.view.View.VISIBLE)
                v.setTextViewText(id, choice.label)
                v.setOnClickPendingIntent(id, choice.intent)
                when (choice.style) {
                    PRIMARY -> { v.setInt(id, "setBackgroundResource", R.drawable.btn_primary_bg); v.setTextColor(id, colors.dark) }
                    DANGER -> { v.setInt(id, "setBackgroundResource", R.drawable.btn_danger_bg); v.setTextColor(id, colors.warn) }
                    MUTED -> { v.setInt(id, "setBackgroundResource", R.drawable.action_bg); v.setTextColor(id, colors.muted) }
                    else -> { v.setInt(id, "setBackgroundResource", R.drawable.action_bg); v.setTextColor(id, colors.amber) }
                }
            }
            v.setTextViewText(R.id.req_summary, request.summary)
            if (large) {
                v.setViewVisibility(R.id.row2, if (shown.size > 2) android.view.View.VISIBLE else android.view.View.GONE)
                val position = if (s.requests.size > 1) " · 1 OF ${s.requests.size}" else ""
                v.setTextViewText(R.id.req_label, (if (request.kind == "question") "JARVIS ASKS" else "NEEDS YOUR APPROVAL") + position)
                v.setTextViewText(R.id.req_detail, request.detail)
                v.setViewVisibility(R.id.req_detail, if (request.detail.isNotEmpty()) android.view.View.VISIBLE else android.view.View.GONE)
                val more = when {
                    s.requests.size > 1 -> "${s.requests.size - 1} more waiting after this one"
                    choices.size > shown.size -> "More choices in the app"
                    else -> ""
                }
                v.setTextViewText(R.id.req_more, more)
                v.setTextViewText(R.id.status, "ONLINE · ${s.computer}")
                v.setTextColor(R.id.status, colors.amber)
                v.setImageViewResource(R.id.dot, R.drawable.dot_online)
                if (s.update.isNotEmpty()) {
                    v.setTextViewText(R.id.badge, "UPDATE ${s.update}")
                    v.setViewVisibility(R.id.badge, android.view.View.VISIBLE)
                }
            }
            return v
        }

        /** What the user can answer: approve or decline a change, or pick an option, or leave it to Jarvis. */
        internal fun choicesFor(context: Context, request: Request): List<Choice> {
            if (request.kind == "question") {
                val options = request.options.take(3).mapIndexed { i, option ->
                    val declines = option.trim().lowercase().startsWith("no")
                    Choice(shortLabel(option), if (declines) DANGER else if (i == 0) PRIMARY else NEUTRAL,
                        decideIntent(context, request, true, option, i))
                }
                return options + Choice("YOUR CALL", MUTED, decideIntent(context, request, false, "", 9))
            }
            val decline = Choice("DECLINE", DANGER, decideIntent(context, request, false, "", 1))
            // Enabling one of Jarvis's own tool servers needs its code read: only the app shows that.
            val approve = if (request.needsReview) Choice("REVIEW IN APP", PRIMARY, action(context, MainActivity.ACTION_CHATS))
            else Choice("APPROVE", PRIMARY, decideIntent(context, request, true, "", 0))
            return listOf(approve, decline)
        }

        private fun shortLabel(option: String): String =
            option.replace(Regex("\\s*\\(recommended\\)", RegexOption.IGNORE_CASE), "").trim().uppercase().take(26)

        private fun decideIntent(context: Context, request: Request, approve: Boolean, answer: String, index: Int): PendingIntent =
            PendingIntent.getBroadcast(
                context, (request.id + index).hashCode(),
                Intent(context, JarvisWidget::class.java).setAction(ACTION_DECIDE)
                    .setData(android.net.Uri.parse("jarvis://decide/${request.id}/$index"))
                    .putExtra("id", request.id).putExtra("approve", approve).putExtra("answer", answer),
                PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
            )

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
        val dark = context.getColor(R.color.jv_bg)
    }
}
