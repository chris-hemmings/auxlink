package au.chris.auxlink

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.util.Log

/**
 * Starts Phone Link after a reboot or an app update: asks Android to bind the
 * service and, with root adb, turns notification access back on if the head
 * unit dropped it (without it the service is never started at all).
 */
class BootReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        if (intent.action != Intent.ACTION_BOOT_COMPLETED &&
            intent.action != Intent.ACTION_MY_PACKAGE_REPLACED) return
        val app = context.applicationContext
        val pending = goAsync()
        Thread {
            try {
                // adb can come up a little after the boot message: a few tries.
                for (i in 1..4) {
                    if (RootAdb.ensureSetup(app)) break
                    Thread.sleep(5000)
                }
                NowPlayingService.rebindIfDown(app, "boot or update")
                if (app.getSharedPreferences("auxlink", Context.MODE_PRIVATE)
                        .getBoolean(CarArtProxy.PREF, false)) {
                    if (RootAdb.applyDirectBt(app)) {
                        // The phone may have connected before we could see it.
                        Thread.sleep(3000)
                        RootAdb.connectPhone(app)
                    }
                }
                RootAdb.maybeGrant(app, "boot", now = true)
            } catch (e: Exception) {
                Log.w("SmoBoot", "boot start: ${e.message}")
            } finally {
                try { pending.finish() } catch (_: Exception) {}
            }
        }.start()
    }
}
