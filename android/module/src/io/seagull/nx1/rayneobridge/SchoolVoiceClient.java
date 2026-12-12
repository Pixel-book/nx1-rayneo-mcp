package io.seagull.nx1.rayneobridge;

import android.content.Context;
import android.content.pm.PackageInfo;
import android.content.pm.PackageManager;
import android.content.pm.ProviderInfo;
import android.content.pm.Signature;
import android.database.Cursor;
import android.os.Looper;
import android.os.SystemClock;
import java.security.MessageDigest;
import java.util.concurrent.Future;
import java.util.concurrent.SynchronousQueue;
import java.util.concurrent.ThreadPoolExecutor;
import java.util.concurrent.TimeUnit;
import org.json.JSONObject;

/** Fixed read-only URI; owner grant and device credentials stay in the module process. */
final class SchoolVoiceClient {
    private static final String PACKAGE="io.seagull.nx1.rayneobridge";
    private static final String SIGNER=io.seagull.nx1.config.PublicConfig.MODULE_SIGNER_SHA256;
    private static final ThreadPoolExecutor CALLS=new ThreadPoolExecutor(0,2,15,TimeUnit.SECONDS,
        new SynchronousQueue<Runnable>(),r->{Thread t=new Thread(r,"NX1-SchoolIPC");t.setDaemon(true);return t;},
        new ThreadPoolExecutor.AbortPolicy());
    static JSONObject query(Context context,long deadline) throws Exception {
        if (Looper.myLooper()==Looper.getMainLooper()) throw new IllegalStateException("background_required");
        long left=deadline-SystemClock.elapsedRealtime();
        if (left<1000 || left>30000) throw new IllegalArgumentException("invalid_deadline");
        Future<JSONObject> pending=CALLS.submit(()->{
            if (SystemClock.elapsedRealtime()>=deadline) throw new IllegalStateException("expired");
            verify(context);
            try (Cursor rows=context.getContentResolver().query(SchoolHostAccess.URI,new String[]{"result"},null,null,null)) {
                if (rows==null || rows.getCount()!=1 || !rows.moveToFirst() || rows.getColumnCount()!=1
                        || !"result".equals(rows.getColumnName(0))) throw new IllegalStateException("invalid_school_result");
                String value=rows.getString(0);
                if (value==null || value.length()>8192) throw new IllegalStateException("invalid_school_result");
                verify(context);
                JSONObject result=new JSONObject(value);
                if (result.has("error")) throw new IllegalStateException("school_unavailable");
                if (!(result.opt("query_receipt") instanceof String)
                        || !result.getString("query_receipt").matches("[a-f0-9]{32}")
                        || !(result.opt("display_text") instanceof String)
                        || result.getString("display_text").isEmpty() || result.getString("display_text").length()>1000
                        || !(result.opt("source_state") instanceof String)) throw new IllegalStateException("invalid_school_result");
                return result;
            }
        });
        // A timeout never frees a worker whose Binder call is still in flight.
        left=deadline-SystemClock.elapsedRealtime();
        if (left<=0) throw new java.util.concurrent.TimeoutException();
        return pending.get(left,TimeUnit.MILLISECONDS);
    }
    private static void verify(Context context)throws Exception {
        if (!OfficialIdentity.HOST.equals(context.getPackageName())
                || OfficialIdentity.verifiedUid(context)!=android.os.Process.myUid()) throw new SecurityException("host_rejected");
        PackageManager pm=context.getPackageManager();
        ProviderInfo provider=pm.resolveContentProvider(PACKAGE+".school",0);
        PackageInfo pkg=pm.getPackageInfo(PACKAGE,PackageManager.GET_SIGNING_CERTIFICATES);
        if (provider==null || !PACKAGE.equals(provider.packageName) || !(PACKAGE+".SchoolProvider").equals(provider.name)
                || !(PACKAGE+".school").equals(provider.authority) || !(PACKAGE+":school").equals(provider.processName)
                || !provider.exported || !provider.enabled || provider.applicationInfo==null || !provider.applicationInfo.enabled
                || !PACKAGE.equals(pkg.packageName) || pkg.applicationInfo==null || pkg.sharedUserId!=null || pkg.signingInfo==null
                || pkg.applicationInfo.uid!=provider.applicationInfo.uid) throw new SecurityException("provider_rejected");
        Signature[] signers=pkg.signingInfo.getApkContentsSigners();
        if (signers==null || signers.length!=1) throw new SecurityException("provider_rejected");
        StringBuilder hex=new StringBuilder();
        for (byte b:MessageDigest.getInstance("SHA-256").digest(signers[0].toByteArray()))
            hex.append(Character.forDigit((b&255)>>>4,16)).append(Character.forDigit(b&15,16));
        if (!SIGNER.contentEquals(hex)) throw new SecurityException("provider_rejected");
    }
}
