package android.content;import android.os.Bundle;import android.net.Uri;import android.database.Cursor;
public abstract class ContentProvider {public static String caller="com.rayneo.venus.pub";public Context getContext(){return new Context();}public String getCallingPackage(){return caller;}
public abstract boolean onCreate();public Bundle call(String m,String i,Bundle e){return null;}
public abstract Cursor query(Uri u,String[]p,String s,String[]a,String o);public abstract String getType(Uri u);
public abstract Uri insert(Uri u,ContentValues v);public abstract int delete(Uri u,String s,String[]a);public abstract int update(Uri u,ContentValues v,String s,String[]a);}