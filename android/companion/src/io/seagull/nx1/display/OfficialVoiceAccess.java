package io.seagull.nx1.display;

import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageInfo;
import android.content.pm.PackageManager;
import android.content.pm.Signature;
import android.net.Uri;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.Locale;

/** The app signature and the tested package revisions are checked independently of OAuth. */
public final class OfficialVoiceAccess {
    static final String HOST="com.rayneo.venus.pub";
    static boolean supported(long version) { return version==554 || version==579; }
    private static final String SIGNER="3489b14e8a241f0c7c98e4e56f1205de472804e964e9d084ce17564f1f4f221f";
    private static final Uri VISIBILITY=Uri.parse("content://io.seagull.nx1.display.voice/observe");
    private OfficialVoiceAccess() { }
    static int verifiedUid(Context context) {
        try {
            PackageInfo pkg=context.getPackageManager().getPackageInfo(HOST,PackageManager.GET_SIGNING_CERTIFICATES);
            if(!HOST.equals(pkg.packageName)||!supported(pkg.getLongVersionCode())||pkg.sharedUserId!=null
                    ||pkg.applicationInfo==null||pkg.signingInfo==null)return -1;
            Signature[] signers=pkg.signingInfo.getApkContentsSigners();
            if(signers==null||signers.length!=1)return -1;
            byte[] digest=MessageDigest.getInstance("SHA-256").digest(signers[0].toByteArray());
            StringBuilder hex=new StringBuilder(64);for(byte b:digest)hex.append(String.format(Locale.ROOT,"%02x",b&255));
            return SIGNER.contentEquals(hex)?pkg.applicationInfo.uid:-1;
        } catch(PackageManager.NameNotFoundException|NoSuchAlgorithmException|SecurityException ignored){return -1;}
    }
    public static void restore(Context context) {
        if(verifiedUid(context)>=0)context.grantUriPermission(HOST,VISIBILITY,Intent.FLAG_GRANT_READ_URI_PERMISSION);
        else context.revokeUriPermission(HOST,VISIBILITY,Intent.FLAG_GRANT_READ_URI_PERMISSION|Intent.FLAG_GRANT_WRITE_URI_PERMISSION);
    }
}
