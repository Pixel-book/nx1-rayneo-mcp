package io.seagull.nx1.rayneobridge;

import android.content.ContentProvider;
import android.content.ContentValues;
import android.content.Context;
import android.content.Intent;
import android.database.Cursor;
import android.net.Uri;
import android.os.Binder;
import android.os.Bundle;

/** Only the pinned official host may report bounded phase metadata. No data reads or commands. */
public final class VoiceObservationProvider extends ContentProvider {
    private static final Uri VISIBILITY = Uri.parse("content://io.seagull.nx1.rayneobridge.voice/observe");

    static void restoreHostVisibility(Context context) {
        if (OfficialIdentity.verifiedUid(context) >= 0) {
            context.grantUriPermission(OfficialIdentity.HOST, VISIBILITY, Intent.FLAG_GRANT_READ_URI_PERMISSION);
        } else {
            context.revokeUriPermission(OfficialIdentity.HOST, VISIBILITY,
                    Intent.FLAG_GRANT_READ_URI_PERMISSION | Intent.FLAG_GRANT_WRITE_URI_PERMISSION);
        }
    }

    @Override public boolean onCreate() { return true; }

    @Override public Bundle call(String method, String arg, Bundle extras) {
        if (Binder.getCallingUid() != OfficialIdentity.verifiedUid(getContext())
                || !OfficialIdentity.HOST.equals(getCallingPackage())) {
            throw new SecurityException("verified_host_required");
        }
        if (!"voice_event".equals(method)) throw new IllegalArgumentException("unknown_operation");
        long identity = Binder.clearCallingIdentity();
        try { return VoiceObservations.accept(arg, extras); }
        finally { Binder.restoreCallingIdentity(identity); }
    }

    @Override public Cursor query(Uri uri, String[] projection, String selection, String[] args, String sort) {
        throw new UnsupportedOperationException();
    }
    @Override public String getType(Uri uri) { return null; }
    @Override public Uri insert(Uri uri, ContentValues values) { throw new UnsupportedOperationException(); }
    @Override public int delete(Uri uri, String selection, String[] args) { throw new UnsupportedOperationException(); }
    @Override public int update(Uri uri, ContentValues values, String selection, String[] args) { throw new UnsupportedOperationException(); }
}
