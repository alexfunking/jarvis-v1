package com.jarvis.app

import android.content.Context
import android.net.Uri
import org.json.JSONArray
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL

/** What the widget shows. `replyAt` is epoch seconds; 0 means no reply is known. */
data class WidgetState(
    val signedIn: Boolean = false,
    val online: Boolean = false,
    val computer: String = "",
    val reply: String = "",
    val replyAt: Long = 0,
    val waiting: Int = 0,
    val items: List<String> = emptyList(),
    val checkedAt: Long = 0,
    val update: String = "",  // the version name of a newer app build a computer offers, or ""
) {
    fun toJson(): String = JSONObject()
        .put("signedIn", signedIn).put("online", online).put("computer", computer).put("reply", reply)
        .put("replyAt", replyAt).put("waiting", waiting).put("items", JSONArray(items)).put("checkedAt", checkedAt)
        .put("update", update).toString()

    companion object {
        fun fromJson(text: String): WidgetState? = try {
            val o = JSONObject(text)
            val list = o.optJSONArray("items") ?: JSONArray()
            WidgetState(
                o.optBoolean("signedIn"), o.optBoolean("online"), o.optString("computer"), o.optString("reply"),
                o.optLong("replyAt"), o.optInt("waiting"), (0 until list.length()).map { list.getString(it) },
                o.optLong("checkedAt"), o.optString("update"),
            )
        } catch (_: Exception) {
            null
        }
    }
}

/** The computers, in the order the app prefers them (the same list the page window uses). */
object Addresses {
    fun list(context: Context): List<String> {
        val saved = context.getSharedPreferences("jarvis", Context.MODE_PRIVATE).getString("addresses", null)
        val text = saved ?: MainActivity.DEFAULT_ADDRESSES.joinToString("\n")
        return text.lines().map { it.trim().trimEnd('/') }.filter { it.isNotEmpty() }
    }

    /** A short name for the widget: LAPTOP and DESKTOP for the defaults, else the first part of the host. */
    fun name(address: String): String {
        val host = Uri.parse(address).host.orEmpty()
        return when {
            host.startsWith("alex-computer") -> "LAPTOP"
            host.startsWith("desktop") -> "DESKTOP"
            else -> host.substringBefore('.').uppercase()
        }
    }
}

/**
 * Asks the computers for what the widget shows: is one up, the last Jarvis reply, and what waits for the user.
 * Read-only calls, HTTPS only, the token never leaves the Authorization header.
 */
object JarvisApi {
    private const val PROBE_MS = 3000
    private const val READ_MS = 8000

    private class Reply(val code: Int, val body: String)

    private fun get(url: String, token: String?, timeout: Int): Reply? = try {
        val connection = URL(url).openConnection() as HttpURLConnection
        connection.connectTimeout = timeout
        connection.readTimeout = timeout
        if (token != null) connection.setRequestProperty("Authorization", "Bearer $token")
        val code = connection.responseCode
        val stream = if (code in 200..299) connection.inputStream else connection.errorStream
        val body = stream?.bufferedReader()?.use { it.readText() }.orEmpty()
        connection.disconnect()
        Reply(code, body)
    } catch (_: Exception) {
        null
    }

    /** The first computer that answers decides; `previous` keeps the last known reply when none does. */
    fun fetch(context: Context, previous: WidgetState?): WidgetState {
        val now = System.currentTimeMillis() / 1000
        for (address in Addresses.list(context)) {
            if (get("$address/api/role", null, PROBE_MS) == null) continue  // any answer, even 401, means it is up
            val host = Uri.parse(address).host ?: continue
            val name = Addresses.name(address)
            val token = TokenStore.load(context, host)
                ?: return WidgetState(signedIn = false, online = true, computer = name, checkedAt = now)
            val approvals = get("$address/api/approvals", token, READ_MS)
            if (approvals == null) continue
            if (approvals.code == 401) {
                TokenStore.forget(context, host)  // the computer no longer knows this token: pair again in the app
                return WidgetState(signedIn = false, online = true, computer = name, checkedAt = now)
            }
            val items = pendingItems(approvals.body)
            val (reply, at) = lastReply(address, token)
            return WidgetState(
                signedIn = true, online = true, computer = name,
                reply = reply ?: previous?.reply.orEmpty(), replyAt = if (reply != null) at else previous?.replyAt ?: 0,
                waiting = items.size, items = items.take(3), checkedAt = now,
            )
        }
        // No computer answers: say so, and keep what was last known so the widget is never blank.
        return (previous ?: WidgetState()).copy(online = false, computer = "", waiting = 0, items = emptyList(), checkedAt = now)
    }

    private fun pendingItems(body: String): List<String> = try {
        val list = JSONArray(body)
        (0 until list.length()).map { list.getJSONObject(it) }.map {
            val summary = it.optString("summary").replace(Regex("\\s+"), " ").trim()
            (if (it.optString("kind") == "question") "? " else "! ") + summary.take(70)
        }
    } catch (_: Exception) {
        emptyList()
    }

    /** The newest Jarvis answer of the most recently used chat, as plain text, and its time. */
    private fun lastReply(address: String, token: String): Pair<String?, Long> {
        try {
            val chats = get("$address/api/conversations", token, READ_MS)?.takeIf { it.code == 200 } ?: return null to 0
            val list = JSONArray(chats.body)
            var newest: JSONObject? = null
            for (i in 0 until list.length()) {
                val chat = list.getJSONObject(i)
                if (chat.optInt("turns") > 0 && (newest == null || chat.optDouble("updated") > newest.optDouble("updated"))) newest = chat
            }
            val id = newest?.optString("id").orEmpty().ifEmpty { return null to 0 }
            val detail = get("$address/api/conversations/$id", token, READ_MS)?.takeIf { it.code == 200 } ?: return null to 0
            val messages = JSONObject(detail.body).optJSONArray("messages") ?: return null to 0
            for (i in messages.length() - 1 downTo 0) {
                val message = messages.getJSONObject(i)
                if (message.optString("role") == "jarvis" && message.optString("text").isNotBlank()) {
                    return plain(message.optString("text")) to message.optDouble("at").toLong()
                }
            }
        } catch (_: Exception) {
        }
        return null to 0
    }

    /** Markdown out, one tidy paragraph, short enough for a widget. */
    fun plain(markdown: String): String = markdown
        .replace(Regex("```[\\s\\S]*?```"), " ")
        .replace(Regex("[*_`#>|]+"), "")
        .replace(Regex("\\[(.*?)]\\(.*?\\)"), "$1")
        .replace(Regex("\\s+"), " ").trim().take(420)
}
