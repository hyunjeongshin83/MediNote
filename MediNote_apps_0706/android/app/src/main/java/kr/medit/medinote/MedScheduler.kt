package kr.medit.medinote

import android.app.AlarmManager
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.os.Build
import org.json.JSONArray
import org.json.JSONObject
import java.util.Calendar

/**
 * 복약 알림 — 앱을 닫아도 울리게 (2026-09-25 · #16 MN-16-6 안드로이드 쪽)
 *
 * 웹 화면(MediNote_app.html 복약 알림 레이어)은 앱이 열려 있는 동안 30초마다 시각을 보고
 * 알림을 띄웁니다. 그래서 앱을 닫으면 알림이 끊겼습니다. 여기서는 같은 일정을
 * AlarmManager 에 걸어 두어, 앱이 닫혀 있거나 폰이 잠겨 있어도 정한 시각에 울립니다.
 * 서버는 필요 없습니다 — 일정도 기록도 이 폰 안에만 있습니다.
 *
 * 흐름
 *   웹 save()  → Native.scheduleMeds(json)  → 여기 save()+reschedule()
 *                json = {on, quiet:{from,to}, items:[{id,name,times:["08:00",…]}]}
 *   정한 시각  → MedAlarmReceiver(MED_FIRE) → 알림(복용했어요 · 10분 뒤) → 다음 날 같은 시각 다시 걺
 *                알람·알림은 시각마다 하나 — 같은 시각의 약은 한 통으로 묶고 본문에 약 이름을 쓰지 않습니다
 *                (「약 N가지 드실 시간이에요」 · 잠금화면에 약 이름이 보이지 않게 · #83 MN-83-4 · #123 MN-123-1 · #36 MN-36-4)
 *   단추       → MedAlarmReceiver(MED_TAKEN · MED_LATER · MED_PASSED) → 기록(log)에 남김 → 웹이 열리면 Native.medsLogTake() 로 가져감
 *   재부팅     → MedAlarmReceiver(BOOT_COMPLETED) → 저장된 일정으로 다시 걺
 *   앱 업데이트 · 시간대/시계 변경 · 정확 알람 권한 변경 → 같은 수신기 → 다시 걺 (#36 MN-36-1)
 *
 * 정확한 시각(setExactAndAllowWhileIdle)은 Android 12 이상에서 사용자가 「알람 및 리마인더」를
 * 허용했을 때만 씁니다. 안 했으면 setAndAllowWhileIdle 로 걸며, 몇 분 늦을 수 있습니다.
 */
object MedScheduler {

    private const val PREFS = "medinote_meds"
    private const val KEY_SCHED = "sched"
    private const val KEY_LOG = "log"
    private const val KEY_CODES = "codes"
    private val skipLock = Any()
    private val logLock = Any()                  // 기록 읽기·쓰기·가져가기를 한 번에 하나씩 — 알림 단추(메인 스레드)와 웹의 medsLogTake(JavaBridge 스레드)가 겹쳐도 기록이 사라지지 않게
    private const val KEY_SHOWN = "shown_"        // 마지막으로 띄운 그 시각 알림에 든 약 id — 건너뛴 뒤 알림을 걷을지 볼 때 씁니다 (PR #206 Codex)
    private const val KEY_SKIP = "skip"          // 오늘 건너뛴 약 {d:"yyyyMMdd", k:["약id|시각"]} (#204 MN-204-1)
    const val CHANNEL = "meds"

    const val ACT_FIRE = "kr.medit.medinote.MED_FIRE"
    const val ACT_TAKEN = "kr.medit.medinote.MED_TAKEN"
    const val ACT_LATER = "kr.medit.medinote.MED_LATER"
    const val ACT_PASSED = "kr.medit.medinote.MED_PASSED"   // 「건너뛰어요」 (#202 MN-202-1)

    private fun prefs(c: Context) = c.getSharedPreferences(PREFS, Context.MODE_PRIVATE)

    fun save(c: Context, json: String) {
        prefs(c).edit().putString(KEY_SCHED, json).apply()
    }

    fun schedule(c: Context): JSONObject? = try {
        prefs(c).getString(KEY_SCHED, null)?.let { JSONObject(it) }
    } catch (_: Exception) { null }

    /** 저장된 일정으로 알람을 전부 다시 겁니다.
     *  매일 알람은 전부 지우고 다시 걸지만, 걸려 있던 「10분 뒤」(code+1)는 그 약·시각이 일정에 남아 있으면 살려 둡니다 —
     *  약을 하나 더 추가하기만 해도 방금 누른 「10분 뒤」가 사라지던 것 (#66 MN-66-2). 일정에서 빠진 약의 「10분 뒤」는 지웁니다. */
    /** keepSnooze=false: 시계·시간대가 바뀐 뒤에는 「10분 뒤」(RTC 벽시계 기준)가 엉뚱한 때 울리므로 지웁니다 (PR #67 Codex) */
    fun reschedule(c: Context, keepSnooze: Boolean = true) {
        ensureChannel(c)
        val am = c.getSystemService(Context.ALARM_SERVICE) as AlarmManager
        val sc = schedule(c)
        val slots = java.util.TreeSet<String>()   // 시각(HH:mm)마다 알람 하나
        if (sc != null && sc.optBoolean("on", false)) {
            val items = sc.optJSONArray("items") ?: JSONArray()
            for (i in 0 until items.length()) {
                val it = items.optJSONObject(i) ?: continue
                val times = it.optJSONArray("times") ?: continue
                for (j in 0 until times.length()) {
                    val t = times.optString(j)
                    if (t.matches(Regex("\\d\\d:\\d\\d"))) slots.add(t)
                }
            }
        }
        val keep = slots.map { requestCode(it) }.toSet()
        val old = try { JSONArray(prefs(c).getString(KEY_CODES, "[]") ?: "[]") } catch (_: Exception) { JSONArray() }
        for (i in 0 until old.length()) {
            val code = old.optInt(i)
            cancel(c, am, code)
            if (!keepSnooze || code !in keep) cancel(c, am, code + 1)
        }
        val codes = JSONArray()
        for (t in slots) { val code = requestCode(t); setAlarm(c, am, code, t, nextOccurrence(t), null); codes.put(code) }
        prefs(c).edit().putString(KEY_CODES, codes.toString()).apply()
        // 이미 떠 있는 복약 알림 중 지금 일정에 없는 시각 것은 걷습니다 — 알림을 끄거나 기록을 지운 뒤 남은 알림의
        // 「복용했어요」·「10분 뒤」가 기록을 다시 만들지 않게 (PR #168 Codex)
        val nm = c.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        try {
            for (sbn in nm.activeNotifications) {
                if (sbn.notification.channelId == CHANNEL && sbn.id !in keep) nm.cancel(sbn.tag, sbn.id)
            }
        } catch (_: Exception) {}
    }

    /** 다음 날 같은 시각 (알림이 울린 뒤 다시 겁니다) */
    fun rescheduleOne(c: Context, time: String) {
        val am = c.getSystemService(Context.ALARM_SERVICE) as AlarmManager
        setAlarm(c, am, requestCode(time), time, nextOccurrence(time), null)
    }

    /** 10분 뒤 한 번 더 — 그 알림에 묶였던 약만 */
    fun snooze(c: Context, time: String, ids: Array<String>) {
        val am = c.getSystemService(Context.ALARM_SERVICE) as AlarmManager
        setAlarm(c, am, requestCode(time) + 1, time, System.currentTimeMillis() + 10 * 60_000L, ids)
    }

    private fun dayKey(): String {
        val d = Calendar.getInstance()
        return "%04d%02d%02d".format(d.get(Calendar.YEAR), d.get(Calendar.MONTH) + 1, d.get(Calendar.DAY_OF_MONTH))
    }

    private fun skippedToday(c: Context): Set<String> = try {
        val o = JSONObject(prefs(c).getString(KEY_SKIP, "{}") ?: "{}")
        if (o.optString("d") != dayKey()) emptySet()
        else (0 until (o.optJSONArray("k")?.length() ?: 0)).map { o.getJSONArray("k").optString(it) }.toSet()
    } catch (_: Exception) { emptySet() }

    /** 오늘 그 약·시각을 건너뛰었는지 — 울릴 때마다 봅니다. 날짜가 바뀌면 저절로 비어 내일부터는 평소대로 울립니다. */
    fun isSkippedToday(c: Context, id: String, time: String): Boolean = "$id|$time" in skippedToday(c)

    /** 앱 안 「건너뛰어요」·알림의 「건너뛰어요」 — 그 약·시각의 대기 중인 「10분 뒤」와 아직 오지 않은 오늘 알림을 거둡니다.
     *  같은 시각의 다른 약은 그대로 울립니다. 알람 자체는 지우지 않아 내일 알림은 평소대로입니다 (#204 MN-204-1). */
    fun skipToday(c: Context, id: String, time: String) {
        if (id.isEmpty() || !time.matches(Regex("\\d\\d:\\d\\d"))) return
        // 읽고-고치고-쓰기를 한 번에 하나씩 — 앱 안 「건너뛰어요」(웹뷰 스레드)와 알림 단추(방송 수신기, 메인 스레드)가 동시에 오면 서로의 추가를 덮어쓸 수 있습니다 (PR #206 Codex)
        val set = synchronized(skipLock) {
            val next = skippedToday(c).toMutableSet().apply { add("$id|$time") }
            prefs(c).edit().putString(KEY_SKIP, JSONObject().put("d", dayKey()).put("k", JSONArray(next.toList())).toString()).commit()
            next
        }
        // 떠 있는 그 시각 알림에 남은 약이 하나도 없으면 걷습니다 (일부만 건너뛰었으면 알림은 그대로 두고, 단추는 건너뛴 약을 거릅니다)
        // 지금 일정의 약 전부가 아니라 떠 있는 알림에 든 약으로 봅니다 — 「10분 뒤」 알림에는 그때 묶인 약만 들어 있고, 그 뒤 같은 시각에 약이 추가됐을 수 있습니다
        val shown = try { JSONArray(prefs(c).getString(KEY_SHOWN + time, null) ?: "[]") } catch (_: Exception) { JSONArray() }
        val shownIds = (0 until shown.length()).map { shown.optString(it) }
        val left = if (shownIds.isNotEmpty()) shownIds.filter { "$it|$time" !in set } else itemsAt(c, time).map { it.first }.filter { "$it|$time" !in set }
        if (left.isEmpty()) (c.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager).cancel(requestCode(time))
    }

    /** 지금 일정에서 그 시각에 먹는 약 (id, 이름) — 같은 약은 한 번만 */
    fun itemsAt(c: Context, time: String): List<Pair<String, String>> {
        val sc = schedule(c) ?: return emptyList()
        if (!sc.optBoolean("on", false)) return emptyList()
        val items = sc.optJSONArray("items") ?: return emptyList()
        val out = ArrayList<Pair<String, String>>()
        for (i in 0 until items.length()) {
            val it = items.optJSONObject(i) ?: continue
            val times = it.optJSONArray("times") ?: continue
            val id = it.optString("id")
            for (j in 0 until times.length()) {
                if (times.optString(j) == time && out.none { p -> p.first == id }) { out.add(Pair(id, it.optString("name"))); break }
            }
        }
        return out
    }

    private fun setAlarm(c: Context, am: AlarmManager, code: Int, time: String, at: Long, ids: Array<String>?) {
        val i = Intent(c, MedAlarmReceiver::class.java).setAction(ACT_FIRE).putExtra("time", time)
        if (ids != null) i.putExtra("ids", ids)
        val pi = PendingIntent.getBroadcast(c, code, i, PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE)
        val exact = Build.VERSION.SDK_INT < 31 || am.canScheduleExactAlarms()
        try {
            if (exact) am.setExactAndAllowWhileIdle(AlarmManager.RTC_WAKEUP, at, pi)
            else am.setAndAllowWhileIdle(AlarmManager.RTC_WAKEUP, at, pi)
        } catch (_: SecurityException) {
            am.setAndAllowWhileIdle(AlarmManager.RTC_WAKEUP, at, pi)
        }
    }

    private fun cancel(c: Context, am: AlarmManager, code: Int) {
        val i2 = Intent(c, MedAlarmReceiver::class.java).setAction(ACT_FIRE)
        val pi = PendingIntent.getBroadcast(c, code, i2, PendingIntent.FLAG_NO_CREATE or PendingIntent.FLAG_IMMUTABLE)
        if (pi != null) { am.cancel(pi); pi.cancel() }
    }

    /** 같은 시각은 늘 같은 번호 — 다시 걸면 이전 것을 덮습니다. 짝수만 써서 +1 은 10분 뒤용으로 남깁니다. */
    private fun requestCode(time: String): Int =
        (("t|" + time).hashCode() and 0x3fffffff) * 2

    private fun nextOccurrence(hhmm: String): Long {
        val (h, m) = hhmm.split(":").map { it.toInt() }
        val cal = Calendar.getInstance().apply {
            set(Calendar.HOUR_OF_DAY, h); set(Calendar.MINUTE, m); set(Calendar.SECOND, 0); set(Calendar.MILLISECOND, 0)
        }
        if (cal.timeInMillis <= System.currentTimeMillis() + 30_000L) cal.add(Calendar.DAY_OF_YEAR, 1)
        return cal.timeInMillis
    }

    /** 조용한 시간 안인지 — 웹 화면과 같은 규칙 */
    fun inQuiet(c: Context, nowMin: Int): Boolean {
        val q = schedule(c)?.optJSONObject("quiet") ?: return false
        fun hm(s: String): Int { val p = s.split(":"); return if (p.size == 2) p[0].toInt() * 60 + p[1].toInt() else 0 }
        val a = hm(q.optString("from", "21:30")); val b = hm(q.optString("to", "08:00"))
        return if (a <= b) nowMin in a until b else (nowMin >= a || nowMin < b)
    }

    fun ensureChannel(c: Context) {
        if (Build.VERSION.SDK_INT < 26) return
        val nm = c.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        if (nm.getNotificationChannel(CHANNEL) != null) return
        nm.createNotificationChannel(NotificationChannel(CHANNEL, "복약 알림", NotificationManager.IMPORTANCE_HIGH).apply {
            description = "정한 시각에 약 드실 때를 알려 드립니다"
        })
    }

    fun notify(c: Context, time: String, meds: List<Pair<String, String>>) {
        ensureChannel(c)
        val nm = c.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        val nid = requestCode(time)
        val ids = meds.map { it.first }.toTypedArray()
        val names = meds.map { it.second }.toTypedArray()
        fun act(action: String, code: Int) = PendingIntent.getBroadcast(
            c, code,
            Intent(c, MedAlarmReceiver::class.java).setAction(action)
                .putExtra("ids", ids).putExtra("names", names).putExtra("time", time).putExtra("nid", nid),
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE)
        val open = PendingIntent.getActivity(c, nid,
            Intent(c, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP).putExtra("mnmd", "open"),
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE)
        val b = Notification.Builder(c).apply {
            if (Build.VERSION.SDK_INT >= 26) setChannelId(CHANNEL)
            setSmallIcon(R.drawable.ic_stat_med)   // 단색 벡터 — 런처 아이콘을 쓰면 상태바에 흰 네모로 뜹니다 (#36 MN-36-2)
            setColor(0xFF0A7168.toInt())          // 기존 --brand 토큰
            setContentTitle("메디노트 복약 알림")
            setContentText("약 ${meds.size}가지 드실 시간이에요 ($time)")
            setContentIntent(open)
            setAutoCancel(true)
            setCategory(Notification.CATEGORY_REMINDER)
            addAction(Notification.Action.Builder(null as android.graphics.drawable.Icon?, "복용했어요", act(ACT_TAKEN, nid + 3)).build())
            addAction(Notification.Action.Builder(null as android.graphics.drawable.Icon?, "10분 뒤", act(ACT_LATER, nid + 5)).build())
            addAction(Notification.Action.Builder(null as android.graphics.drawable.Icon?, "건너뛰어요", act(ACT_PASSED, nid + 7)).build())
            if (Build.VERSION.SDK_INT < 26) setPriority(Notification.PRIORITY_HIGH)
        }
        nm.notify(nid, b.build())
        prefs(c).edit().putString(KEY_SHOWN + time, JSONArray(ids.toList()).toString()).apply()
    }

    /** 기록 — 웹이 열리면 가져가서 localStorage 기록에 합칩니다 */
    fun addLog(c: Context, action: String, id: String, name: String, time: String) {
        synchronized(logLock) {
            val arr = try { JSONArray(prefs(c).getString(KEY_LOG, "[]") ?: "[]") } catch (_: Exception) { JSONArray() }
            arr.put(JSONObject().put("action", action).put("id", id).put("name", name).put("time", time).put("at", System.currentTimeMillis()))
            val trimmed = JSONArray()
            val start = maxOf(0, arr.length() - 500)
            for (i in start until arr.length()) trimmed.put(arr.get(i))
            prefs(c).edit().putString(KEY_LOG, trimmed.toString()).apply()
        }
    }

    /** 기록을 돌려주고 비웁니다 */
    fun takeLog(c: Context): String = synchronized(logLock) {
        val s = prefs(c).getString(KEY_LOG, "[]") ?: "[]"
        prefs(c).edit().remove(KEY_LOG).apply()
        s
    }
}
