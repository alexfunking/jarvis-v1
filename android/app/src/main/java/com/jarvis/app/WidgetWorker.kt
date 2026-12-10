package com.jarvis.app

import android.content.Context
import androidx.work.Worker
import androidx.work.WorkerParameters

/** The periodic refresh (every 15 minutes). The work itself is [JarvisWidget.updateNow], shared with the taps. */
class WidgetWorker(context: Context, params: WorkerParameters) : Worker(context, params) {
    override fun doWork(): Result {
        JarvisWidget.updateNow(applicationContext)
        return Result.success()
    }
}
