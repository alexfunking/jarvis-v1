package com.jarvis.app

import android.content.Context
import android.net.Uri
import org.json.JSONArray
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL

/** One thing waiting for the user: a change to approve or a question with choices. */
data class Request(
    val id: String,
    val kind: String,  // "change" or "question"
    val tool: String,
    val summary: String,
    val detail: String,  // a short piece of what would change; "" for a question
    val options: List<String>,
    val address: String = "",  // the computer that holds this request ("" in states saved by older versions)
) {
    /** Enabling one of Jarvis's own tool servers needs its code read, which the widget cannot show. */
    val needsReview: Boolean get() = tool.endsWith("propose_mcp")

    fun toJson(): JSONObject = JSONObject().put("id", id).put("kind", kind).put("tool", tool).put("summary", summary)
        .put("detail", detail).put("options", JSONArray(options)).put("address", address)

    companion object {
        fun fromJson(o: JSONObject): Request {
            val list = o.optJSONArray("options") ?: JSONArray()
            return Request(o.optString("id"), o.optString("kind", "change"), o.optString("tool"), o.optString("summary"),
                o.optString("detail"), (0 until list.length()).map { list.getString(it) }, o.optString("address"))
        }
    }
}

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
    val address: String = "",  // the computer the requests below belong to
    val requests: List<Request> = emptyList(),  // oldest first
) {
    fun toJson(): String = JSONObject()
        .put("signedIn", signedIn).put("online", online).put("computer", computer).put("reply", reply)
        .put("replyAt", replyAt).put("waiting", waiting).put("items", JSONArray(items)).put("checkedAt", checkedAt)
        .put("update", update).put("address", address).put("requests", JSONArray(requests.map { it.toJson() }))
        .toString()

    companion object {
        fun fromJson(text: String): WidgetState? = try {
            val o = JSONObject(text)
            val list = o.optJSONArray("items") ?: JSONArray()
            WidgetState(
                o.optBoolean("signedIn"), o.optBoolean("online"), o.optString("computer"), o.optString("reply"),
                o.optLong("replyAt"), o.optInt("waiting"), (0 until list.length()).map { list.getString(it) },
                o.optLong("checkedAt"), o.optString("update"), o.optString("address"),
                (o.optJSONArray("requests") ?: JSONArray()).let { r -> (0 until r.length()).map { Request.fromJson(r.getJSONObject(it)) } },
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
        val list = text.lines().map { it.trim().trimEnd('/') }.filter { it.isNotEmpty() }
        // The old default put the laptop first; the desktop is the main computer, so it goes first now. A list the
        // user wrote themselves is left alone.
        return if (list == MainActivity.OLD_DEFAULT_ADDRESSES) MainActivity.DEFAULT_ADDRESSES else list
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

    /** One computer that answered and is signed in, with what it holds. */
    private class Up(val name: String, val address: String, val requests: List<Request>, val reply: String?, val replyAt: Long)

    /**
     * Asks every computer that answers, in the order the app prefers them (the desktop first), and shows them
     * together: what waits on any of them, the newest reply of any, and which are up. A request keeps the address
     * of the computer that holds it, so an answer goes back to the right one. `previous` keeps the last known
     * reply when none answers.
     */
    fun fetch(context: Context, previous: WidgetState?): WidgetState {
        val now = System.currentTimeMillis() / 1000
        val up = mutableListOf<Up>()
        var unpaired: WidgetState? = null  // a computer that is up but does not know this phone yet
        for (address in Addresses.list(context)) {
            if (get("$address/api/role", null, PROBE_MS) == null) continue  // any answer, even 401, means it is up
            val host = Uri.parse(address).host ?: continue
            val name = Addresses.name(address)
            val token = TokenStore.load(context, host)
            if (token == null) {
                if (unpaired == null) unpaired = WidgetState(signedIn = false, online = true, computer = name, checkedAt = now)
                continue
            }
            val approvals = get("$address/api/approvals", token, READ_MS) ?: continue
            if (approvals.code == 401) {
                TokenStore.forget(context, host)  // the computer no longer knows this token: pair again in the app
                if (unpaired == null) unpaired = WidgetState(signedIn = false, online = true, computer = name, checkedAt = now)
                continue
            }
            val (reply, at) = lastReply(address, token)
            up += Up(name, address, parseRequests(approvals.body, address), reply, at)
        }
        if (up.isEmpty()) {
            // Paired nowhere but a computer is up: say so. Otherwise none answers: keep what was last known.
            unpaired?.let { return it }
            return (previous ?: WidgetState()).copy(
                online = false, computer = "", waiting = 0, items = emptyList(), requests = emptyList(), checkedAt = now,
            )
        }
        val requests = up.flatMap { it.requests }
        val items = requests.map { (if (it.kind == "question") "? " else "! ") + it.summary.take(70) }
        val newest = up.filter { it.reply != null }.maxByOrNull { it.replyAt }
        return WidgetState(
            signedIn = true, online = true, computer = up.joinToString(" + ") { it.name },
            reply = newest?.reply ?: previous?.reply.orEmpty(), replyAt = if (newest != null) newest.replyAt else previous?.replyAt ?: 0,
            waiting = items.size, items = items.take(3), checkedAt = now, address = up.first().address, requests = requests,
        )
    }

    /** The requests waiting for the user, oldest first, in the words the Brain wrote (never the full code). */
    private fun parseRequests(body: String, address: String): List<Request> = try {
        val list = JSONArray(body)
        (0 until list.length()).map { list.getJSONObject(it) }.filter { it.optString("state", "pending") == "pending" }.map {
            val options = it.optJSONArray("options") ?: JSONArray()
            Request(
                it.optString("id"), it.optString("kind", "change"), it.optString("tool"),
                it.optString("summary").replace(Regex("\\s+"), " ").trim().take(220),
                if (it.optString("kind") == "question") "" else snippet(it.optString("detail")),
                (0 until options.length()).map { i -> options.getString(i) }, address,
            )
        }.filter { it.id.isNotEmpty() }
    } catch (_: Exception) {
        emptyList()
    }

    /** The first lines of what would change, flattened, so the user sees what they approve. */
    private fun snippet(detail: String): String = detail.lineSequence().map { it.trim() }.filter { it.isNotEmpty() }
        .take(4).joinToString("  ").take(160)

    /** Answer one request on the computer that holds it. True when the computer took the answer. */
    fun decide(context: Context, address: String, id: String, approve: Boolean, answer: String): Boolean {
        val host = Uri.parse(address).host ?: return false
        val token = TokenStore.load(context, host) ?: return false
        return try {
            val connection = URL("$address/api/approvals/$id").openConnection() as HttpURLConnection
            connection.requestMethod = "POST"
            connection.doOutput = true
            connection.connectTimeout = 4000
            connection.readTimeout = READ_MS
            connection.setRequestProperty("Authorization", "Bearer $token")
            connection.setRequestProperty("Content-Type", "application/json")
            connection.outputStream.use { it.write(JSONObject().put("approve", approve).put("answer", answer).toString().toByteArray()) }
            val ok = connection.responseCode in 200..299
            connection.disconnect()
            ok
        } catch (_: Exception) {
            false
        }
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
