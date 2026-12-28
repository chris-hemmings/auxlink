package au.chris.auxlink;

import android.bluetooth.BluetoothAdapter;
import android.bluetooth.BluetoothClass;
import android.bluetooth.BluetoothDevice;
import android.bluetooth.BluetoothProfile;
import android.content.Context;
import android.hardware.usb.UsbDevice;
import android.media.AudioAttributes;
import android.os.Bundle;
import android.os.Handler;
import android.os.IBinder;
import android.os.Looper;

import java.lang.reflect.Method;
import java.util.Collections;
import java.util.List;

/**
 * Runs as root, outside the app, started by RootAdb through the head unit's
 * own root adb:
 *
 *   CLASSPATH=&lt;this APK&gt; app_process /system/bin au.chris.auxlink.RootHelper grant 1209 1,2 &lt;uid&gt;
 *
 * Gives the app (uid) USB permission for the auxlink devices (vendor 1209,
 * products 0001 = XIAO, 0002 = the Pi's USB-C port) that are plugged in now -
 * the same thing tapping Allow on Android's USB prompt does, without the
 * prompt. Android's USB service lets root do this (it holds every
 * permission). The grant lasts until the device is unplugged; the app asks
 * again at the next plug-in.
 *
 *   ... RootHelper volmax
 *
 * Switches off Android's hearing-safety ("safe media volume") limiter right
 * now - what tapping OK on its warning does - so the app's own volume set
 * goes to 100%. (The audio service lets root do this too.)
 *
 *   ... RootHelper route &lt;device-type&gt; &lt;address&gt;  |  route clear
 *
 * Tells Android to send media to that output (or to forget that), the same
 * setting a system app uses. Forgotten at a reboot.
 *
 *   ... RootHelper phone
 *
 * Connects the messages (MAP client) and contacts (PBAP client) profiles to
 * every paired phone. Android doesn't do that by itself on a head unit that
 * isn't Android Automotive, and apps aren't allowed to.
 *
 * Plain Java, no app classes: it runs in a bare app_process.
 * Prints one result line: "OK ..." or "ERR ...".
 */
public final class RootHelper {
    private RootHelper() {}

    public static void main(String[] args) {
        try {
            if (args.length >= 1 && "phone".equals(args[0])) {
                phone();
                return;
            }
            if (args.length >= 1 && "volmax".equals(args[0])) {
                volmax();
                return;
            }
            if (args.length >= 2 && "route".equals(args[0])) {
                route(args);
                return;
            }
            if (args.length < 4 || !"grant".equals(args[0])) {
                System.out.println("ERR usage: grant <vid-hex> <pid-hex,pid-hex> <uid> | volmax");
                return;
            }
            int vid = Integer.parseInt(args[1], 16);
            String[] pidList = args[2].split(",");
            int[] pids = new int[pidList.length];
            for (int i = 0; i < pidList.length; i++) pids[i] = Integer.parseInt(pidList[i], 16);
            int uid = Integer.parseInt(args[3]);

            Class<?> sm = Class.forName("android.os.ServiceManager");
            IBinder b = (IBinder) sm.getMethod("getService", String.class).invoke(null, "usb");
            if (b == null) { System.out.println("ERR no usb service"); return; }
            Object usb = Class.forName("android.hardware.usb.IUsbManager$Stub")
                    .getMethod("asInterface", IBinder.class).invoke(null, b);

            Bundle devices = new Bundle();
            usb.getClass().getMethod("getDeviceList", Bundle.class).invoke(usb, devices);
            Method grant = usb.getClass().getMethod("grantDevicePermission", UsbDevice.class, int.class);

            int n = 0;
            for (String key : devices.keySet()) {
                Object o = devices.get(key);
                if (!(o instanceof UsbDevice)) continue;
                UsbDevice d = (UsbDevice) o;
                if (d.getVendorId() != vid) continue;
                boolean match = false;
                for (int p : pids) if (d.getProductId() == p) match = true;
                if (!match) continue;
                grant.invoke(usb, d, uid);
                n++;
            }
            System.out.println("OK granted " + n);
        } catch (Throwable t) {
            Throwable c = t.getCause() != null ? t.getCause() : t;
            System.out.println("ERR " + c.getClass().getSimpleName() + ": " + c.getMessage());
        }
    }

    private static final int PBAP_CLIENT = 17;
    private static final int MAP_CLIENT = 18;

    /** See "phone" above. Exits the process itself: the Bluetooth callbacks
     *  need a running looper. */
    private static void phone() throws Exception {
        Looper.prepareMainLooper();
        Class<?> at = Class.forName("android.app.ActivityThread");
        Object thread = at.getMethod("systemMain").invoke(null);
        final Context ctx = (Context) at.getMethod("getSystemContext").invoke(thread);
        try {
            at.getMethod("initializeMainlineModules").invoke(null);
        } catch (Throwable ignored) {
            // Already done, or an Android that doesn't need it.
        }
        final BluetoothAdapter adapter = systemAdapter();
        final int[] waiting = {2};
        BluetoothProfile.ServiceListener listener = new BluetoothProfile.ServiceListener() {
            @Override public void onServiceConnected(int id, BluetoothProfile proxy) {
                String name = id == MAP_CLIENT ? "messages" : "contacts";
                try {
                    Method policy = proxy.getClass().getMethod(
                            "setConnectionPolicy", BluetoothDevice.class, int.class);
                    int n = 0;
                    System.out.println("bonded " + adapter.getBondedDevices().size()
                            + ", Bluetooth on " + adapter.isEnabled());
                    for (BluetoothDevice d : adapter.getBondedDevices()) {
                        BluetoothClass c = d.getBluetoothClass();
                        int major = c == null ? -1 : c.getMajorDeviceClass();
                        System.out.println("device " + d.getName() + ", class " + major);
                        // Every paired phone: one that is out of range just
                        // fails to connect.
                        if (major != BluetoothClass.Device.Major.PHONE) continue;
                        // 100 = allowed; setting it also connects.
                        policy.invoke(proxy, d, 100);
                        n++;
                    }
                    System.out.println("OK " + name + " " + n);
                } catch (Throwable t) {
                    Throwable c = t.getCause() != null ? t.getCause() : t;
                    System.out.println("ERR " + name + " " + c);
                }
                // A moment for the request to reach the Bluetooth process.
                if (--waiting[0] == 0) new Handler(Looper.getMainLooper())
                        .postDelayed(() -> System.exit(0), 2000);
            }
            @Override public void onServiceDisconnected(int id) {}
        };
        adapter.getProfileProxy(ctx, listener, MAP_CLIENT);
        adapter.getProfileProxy(ctx, listener, PBAP_CLIENT);
        new Handler(Looper.getMainLooper()).postDelayed(() -> {
            System.out.println("ERR Bluetooth didn't answer");
            System.exit(1);
        }, 10000);
        Looper.loop();
    }

    /**
     * A Bluetooth adapter used as Android's system user. On this head unit the
     * person logged in is user 10, and Bluetooth only answers the active user
     * or the system: root and shell count as user 0, so names and types come
     * back blank ("Not allowed for non-active user and non-system..."). By
     * reflection: hidden calls, fine in a bare app_process.
     */
    private static BluetoothAdapter systemAdapter() throws Exception {
        final int system = 1000;
        // This thread only, which is the one that makes the Bluetooth calls.
        Class.forName("android.system.Os").getMethod("setuid", int.class).invoke(null, system);
        Class<?> builder = Class.forName("android.content.AttributionSource$Builder");
        Object b = builder.getConstructor(int.class).newInstance(system);
        builder.getMethod("setPackageName", String.class).invoke(b, "android");
        Object source = builder.getMethod("build").invoke(b);
        return (BluetoothAdapter) BluetoothAdapter.class
                .getMethod("createAdapter", Class.forName("android.content.AttributionSource"))
                .invoke(null, source);
    }

    /** Set (or clear) the preferred output of the strategy media plays on. */
    private static void route(String[] args) throws Exception {
        Class<?> sm = Class.forName("android.os.ServiceManager");
        IBinder b = (IBinder) sm.getMethod("getService", String.class).invoke(null, "audio");
        if (b == null) { System.out.println("ERR no audio service"); return; }
        Class<?> iface = Class.forName("android.media.IAudioService");
        Object audio = Class.forName("android.media.IAudioService$Stub")
                .getMethod("asInterface", IBinder.class).invoke(null, b);

        Class<?> sc = Class.forName("android.media.audiopolicy.AudioProductStrategy");
        List<?> all = (List<?>) sc.getMethod("getAudioProductStrategies").invoke(null);
        AudioAttributes media = new AudioAttributes.Builder()
                .setUsage(AudioAttributes.USAGE_MEDIA).build();
        Method supports = sc.getMethod("supportsAudioAttributes", AudioAttributes.class);
        int id = -1;
        for (Object s : all) {
            if ((Boolean) supports.invoke(s, media)) {
                id = (Integer) sc.getMethod("getId").invoke(s);
                break;
            }
        }
        if (id < 0) { System.out.println("ERR no media strategy"); return; }

        if ("clear".equals(args[1])) {
            Object r = iface.getMethod("removePreferredDevicesForStrategy", int.class).invoke(audio, id);
            System.out.println("OK cleared " + r);
            return;
        }
        if (args.length < 3) { System.out.println("ERR usage: route <type> <address>"); return; }
        Class<?> ada = Class.forName("android.media.AudioDeviceAttributes");
        Object device = ada.getConstructor(int.class, int.class, String.class)
                .newInstance(2 /* ROLE_OUTPUT */, Integer.parseInt(args[1]), args[2]);
        Object r = iface.getMethod("setPreferredDevicesForStrategy", int.class, List.class)
                .invoke(audio, id, Collections.singletonList(device));
        System.out.println(Integer.valueOf(0).equals(r) ? "OK routed" : "ERR audio service said " + r);
    }

    /** IAudioService.disableSafeMediaVolume(callingPackage): the warning's OK. */
    private static void volmax() throws Exception {
        Class<?> sm = Class.forName("android.os.ServiceManager");
        IBinder b = (IBinder) sm.getMethod("getService", String.class).invoke(null, "audio");
        if (b == null) { System.out.println("ERR no audio service"); return; }
        Object audio = Class.forName("android.media.IAudioService$Stub")
                .getMethod("asInterface", IBinder.class).invoke(null, b);
        for (Method m : audio.getClass().getMethods()) {
            if (!m.getName().equals("disableSafeMediaVolume")) continue;
            Class<?>[] p = m.getParameterTypes();
            if (p.length == 1 && p[0] == String.class) m.invoke(audio, "com.android.systemui");
            else if (p.length == 0) m.invoke(audio);
            else continue;
            System.out.println("OK safe volume off");
            return;
        }
        System.out.println("ERR no disableSafeMediaVolume on this Android");
    }
}
