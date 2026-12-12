package io.seagull.nx1.rayneobridge;

import android.content.Context;
import android.content.pm.PackageInfo;
import android.content.pm.PackageManager;
import android.content.pm.Signature;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.Locale;

final class OfficialIdentity {
    static final String HOST = "com.rayneo.venus.pub";
    private static final String SIGNER = "3489b14e8a241f0c7c98e4e56f1205de472804e964e9d084ce17564f1f4f221f";

    static final class Layout {
        final long version;
        final String manager, listener, configStore, plugin, askHelper, askRecord, transport, storeField;
        Layout(long v, String m, String l, String c, String p, String a, String r, String t, String f) {
            version=v; manager=m; listener=l; configStore=c; plugin=p;
            askHelper=a; askRecord=r; transport=t; storeField=f;
        }
    }
    private static final Layout BUILD_554 = new Layout(554, "am0.k", "am0.k$c", "dm0.a",
            "com.rayneo.rayneo_venus_sdk_plugin.m", "com.rayneo.rayneo_venus_sdk_plugin.x",
            "com.rayneo.rayneo_venus_sdk_plugin.x$b", "com.rayneo.rayneo_venus_sdk_plugin.x1", "s");
    private static final Layout BUILD_579 = new Layout(579, "tm0.d", "tm0.d$c", "wm0.a",
            "com.rayneo.rayneo_venus_sdk_plugin.n", "com.rayneo.rayneo_venus_sdk_plugin.y",
            "com.rayneo.rayneo_venus_sdk_plugin.y$b", "com.rayneo.rayneo_venus_sdk_plugin.z1", "t");

    static Layout forVersion(long version) {
        return version == 554 ? BUILD_554 : version == 579 ? BUILD_579 : null;
    }
    static Layout layout(Context context) {
        PackageInfo pkg = verifiedPackage(context);
        if (pkg == null) throw new SecurityException("host_unverified");
        return forVersion(pkg.getLongVersionCode());
    }

    static int verifiedUid(Context context) {
        PackageInfo pkg = verifiedPackage(context);
        return pkg == null ? -1 : pkg.applicationInfo.uid;
    }
    private static PackageInfo verifiedPackage(Context context) {
        try {
            PackageInfo pkg = context.getPackageManager().getPackageInfo(HOST, PackageManager.GET_SIGNING_CERTIFICATES);
            if (!HOST.equals(pkg.packageName) || forVersion(pkg.getLongVersionCode()) == null || pkg.sharedUserId != null
                    || pkg.applicationInfo == null || pkg.signingInfo == null) return null;
            Signature[] signers = pkg.signingInfo.getApkContentsSigners();
            if (signers == null || signers.length != 1) return null;
            byte[] digest = MessageDigest.getInstance("SHA-256").digest(signers[0].toByteArray());
            StringBuilder hex = new StringBuilder(64);
            for (byte value : digest) hex.append(String.format(Locale.ROOT, "%02x", value & 255));
            return SIGNER.contentEquals(hex) ? pkg : null;
        } catch (PackageManager.NameNotFoundException | NoSuchAlgorithmException | SecurityException ignored) {
            return null;
        }
    }
}
