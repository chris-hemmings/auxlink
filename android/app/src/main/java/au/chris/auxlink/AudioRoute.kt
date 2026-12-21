package au.chris.auxlink

import android.content.Context
import android.media.AudioAttributes
import android.media.AudioDeviceInfo
import android.media.AudioManager
import android.os.Build
import android.os.SystemClock
import android.util.Log

/**
 * Keeps this device's media sound going to the auxlink's USB sound card.
 *
 * The serial link (track info, buttons) can work while Android sends the
 * sound somewhere else: everything looks connected and the car is silent.
 * So check where media is going and, with the head unit's root adb, tell
 * Android to prefer the USB card. The preference is forgotten at a reboot or
 * an audio restart, so it is checked all the time. It only applies while the
 * card is there: unplug it and Android uses its usual output again.
 */
object AudioRoute {
    private const val TAG = "SmoAudioRoute"
    private const val PREF_FORCE = "force_usb_audio"

    enum class State {
        /** Never seen the auxlink here, or it is used over Bluetooth. */
        NOT_USED,
        /** It has been here before, and isn't on USB now. */
        NO_DEVICE,
        /** On USB, but Android has no sound card for it. */
        NO_SOUND_CARD,
        /** Media is going somewhere else: the car hears nothing. */
        ELSEWHERE,
        /** Media goes to the auxlink (or, before Android 13, can't be told). */
        OK,
    }

    @Volatile var state = State.NOT_USED
        private set
    /** Where media is going instead, when [state] is ELSEWHERE. */
    @Volatile var elsewhere = ""
        private set

    private var nextFix = 0L
    private var tries = 0
    private var forcedCard = ""

    private fun prefs(ctx: Context) = ctx.getSharedPreferences("auxlink", Context.MODE_PRIVATE)

    /** The "Always send sound to the car" switch (on unless turned off). */
    fun enabled(ctx: Context) = prefs(ctx).getBoolean(PREF_FORCE, true)

    fun setEnabled(ctx: Context, on: Boolean) {
        prefs(ctx).edit().putBoolean(PREF_FORCE, on).apply()
        tries = 0; nextFix = 0; forcedCard = ""
        if (!on) RootAdb.clearRoute(ctx)
    }

    /** A sound device came or went: try again at once. */
    fun reset() { tries = 0; nextFix = 0; forcedCard = "" }

    private fun isUsb(d: AudioDeviceInfo) = d.type == AudioDeviceInfo.TYPE_USB_DEVICE ||
        d.type == AudioDeviceInfo.TYPE_USB_HEADSET || d.type == AudioDeviceInfo.TYPE_USB_ACCESSORY

    /** The auxlink's output: by name, else the only USB output there is. */
    private fun card(am: AudioManager, plugged: Boolean): AudioDeviceInfo? {
        val usb = am.getDevices(AudioManager.GET_DEVICES_OUTPUTS).filter { isUsb(it) }
        return usb.firstOrNull { it.productName?.toString()?.contains("AuxLink", true) == true }
            ?: if (plugged) usb.singleOrNull() else null
    }

    private fun name(type: Int) = when (type) {
        AudioDeviceInfo.TYPE_BUILTIN_SPEAKER -> "the built-in speaker"
        AudioDeviceInfo.TYPE_WIRED_HEADPHONES, AudioDeviceInfo.TYPE_WIRED_HEADSET -> "the wired output"
        AudioDeviceInfo.TYPE_LINE_ANALOG, AudioDeviceInfo.TYPE_LINE_DIGITAL,
        AudioDeviceInfo.TYPE_AUX_LINE -> "the line output"
        AudioDeviceInfo.TYPE_BLUETOOTH_A2DP, AudioDeviceInfo.TYPE_BLUETOOTH_SCO -> "Bluetooth"
        AudioDeviceInfo.TYPE_HDMI -> "HDMI"
        else -> "another output"
    }

    /** Look, and fix if needed. Call on the main thread, as often as liked. */
    fun check(ctx: Context): State {
        val am = ctx.getSystemService(AudioManager::class.java) ?: return state
        val plugged = UsbLink(ctx).findDevice() != null
        val card = card(am, plugged)
        if (plugged || card != null) prefs(ctx).edit().putBoolean("seen_usb", true).apply()
        if (card == null) {
            state = when {
                plugged -> State.NO_SOUND_CARD
                NowPlayingService.linkKind == "Bluetooth" -> State.NOT_USED
                prefs(ctx).getBoolean("seen_usb", false) -> State.NO_DEVICE
                else -> State.NOT_USED
            }
            forcedCard = ""
            return state
        }
        var going = State.OK
        if (Build.VERSION.SDK_INT >= 33) {
            val media = AudioAttributes.Builder().setUsage(AudioAttributes.USAGE_MEDIA).build()
            val to = am.getAudioDevicesForAttributes(media)
            if (to.isNotEmpty() && to.none { it.type == card.type }) {
                going = State.ELSEWHERE
                elsewhere = name(to[0].type)
            }
        }
        state = going
        if (going == State.OK) tries = 0
        // Set the preference once for each new card even when the sound is
        // already going there, and again whenever it has wandered off.
        val id = card.address
        if (enabled(ctx) && (going == State.ELSEWHERE || forcedCard != id) &&
            SystemClock.elapsedRealtime() >= nextFix) {
            tries++
            // 15 s, doubling to 10 min, if it won't take.
            nextFix = SystemClock.elapsedRealtime() + minOf(600_000L, 15_000L shl minOf(tries - 1, 6))
            Log.i(TAG, "Sending media to the USB card (type ${card.type}, $id); was $going")
            if (RootAdb.setRoute(ctx, card.type, id)) forcedCard = id
        }
        return state
    }

    /** One line for the notification and the app screen; null = nothing wrong. */
    fun problem(ctx: Context): String? = when (state) {
        State.ELSEWHERE -> "Sound is going to $elsewhere, not the car" + when {
            !enabled(ctx) -> ""
            !RootAdb.adbOn(ctx) -> ". Turn on USB debugging so Phone Link can fix it"
            tries > 1 -> ". Automatic fix hasn't worked yet: " + RootAdb.routeStatus
            else -> ". Fixing…"
        }
        State.NO_SOUND_CARD -> "The Pi is on USB but its sound card is missing: replug the cable"
        State.NO_DEVICE -> "The Pi isn't showing on USB: check the cable"
        else -> null
    }
}
