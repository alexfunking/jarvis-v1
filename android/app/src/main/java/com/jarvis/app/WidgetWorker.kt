package com.jarvis.app

import android.content.Context
import androidx.work.Worker
import androidx.work.WorkerParameters

/** Asks the computers what the widget should show, keeps it for the next time, and redraws the widget. */
class WidgetWorker(context: Context, params: WorkerParameters) : Worker(context, params) {
    override fun doWork(): Result {
        val context = applicationContext
        val base = try {
            JarvisApi.fetch(context, JarvisWidget.cached(context))
        } catch (_: Exception) {
            (JarvisWidget.cached(context) ?: WidgetState()).copy(online = false, checkedAt = System.currentTimeMillis() / 1000)
        }
        // A newer build on a computer: said on the widget and, once per version, in a notification.
        val state = base.copy(update = try { AppUpdater.refresh(context) } catch (_: Exception) { "" })
        JarvisWidget.saveState(context, state)
        JarvisWidget.render(context, state)
        return Result.success()
    }
}
