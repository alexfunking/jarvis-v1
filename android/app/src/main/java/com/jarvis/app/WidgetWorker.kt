package com.jarvis.app

import android.content.Context
import androidx.work.Worker
import androidx.work.WorkerParameters

/** Asks the computers what the widget should show, keeps it for the next time, and redraws the widget. */
class WidgetWorker(context: Context, params: WorkerParameters) : Worker(context, params) {
    override fun doWork(): Result {
        val context = applicationContext
        val state = try {
            JarvisApi.fetch(context, JarvisWidget.cached(context))
        } catch (_: Exception) {
            (JarvisWidget.cached(context) ?: WidgetState()).copy(online = false, checkedAt = System.currentTimeMillis() / 1000)
        }
        JarvisWidget.saveState(context, state)
        JarvisWidget.render(context, state)
        return Result.success()
    }
}
