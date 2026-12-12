package io.seagull.nx1.rayneobridge;

import android.content.Context;
import android.content.SharedPreferences;
import java.util.Map;
import org.json.JSONObject;

/** Only non-identity model preferences. All disk calls belong on a private worker. */
final class OfficialModelTemplateCache {
    private static final String FILE = "nx1_official_model_template";
    private static final String[] KEYS = {"model", "language", "locale", "time_zone", "region"};
    private final Context context;
    private final long build;
    private String state = "not_read";
    private long reads, hits, writes, rejected;

    static final class Template {
        final long build;
        final String environment;
        final String[] values;
        Template(long b, String e, String[] v) {
            if ((b != 554 && b != 579) || e == null || !e.matches("PRODUCT|PRE_PRODUCT|TEST|DEV|CUSTOM")
                    || v == null || v.length != 5) throw new IllegalArgumentException("invalid_template");
            for (String item:v) validate(item);
            if (v[0] == null || v[0].trim().isEmpty()) throw new IllegalArgumentException("invalid_template");
            build=b; environment=e; values=v.clone();
        }
    }

    OfficialModelTemplateCache(Context host, long version) {
        if (host == null || version != 554 && version != 579) throw new IllegalArgumentException("invalid_cache_host");
        Context app = host.getApplicationContext();
        context = app == null ? host : app;
        build = version;
    }
    static void validate(String value) {
        if (value == null) return;
        if (value.length() > 512) throw new IllegalArgumentException("invalid_template");
        for (int i=0;i<value.length();i++) {
            char c=value.charAt(i);
            if (Character.isISOControl(c)) throw new IllegalArgumentException("invalid_template");
            if (Character.isHighSurrogate(c)) {
                if (++i == value.length() || !Character.isLowSurrogate(value.charAt(i))) throw new IllegalArgumentException("invalid_template");
            } else if (Character.isLowSurrogate(c)) throw new IllegalArgumentException("invalid_template");
        }
    }
    Template load(String environment) {
        synchronized(this) { reads++; }
        try {
            Map<String,?> saved = context.getSharedPreferences(FILE,Context.MODE_PRIVATE).getAll();
            if (saved.isEmpty()) { note("miss"); return null; }
            for (String key:saved.keySet()) {
                if (!key.matches("schema|build|environment|model|language|locale|time_zone|region")) throw new IllegalArgumentException("invalid_template");
            }
            if (!Integer.valueOf(1).equals(saved.get("schema")) || !(saved.get("build") instanceof Long))
                throw new IllegalArgumentException("invalid_template");
            if (((Long)saved.get("build")).longValue()!=build) { note("build_mismatch"); return null; }
            Object env=saved.get("environment");
            if (!(env instanceof String)) throw new IllegalArgumentException("invalid_template");
            if (!env.equals(environment)) { note("environment_mismatch"); return null; }
            String[] values=new String[5];
            for (int i=0;i<KEYS.length;i++) {
                Object value=saved.get(KEYS[i]);
                if (value!=null && !(value instanceof String)) throw new IllegalArgumentException("invalid_template");
                values[i]=(String)value;
            }
            Template result=new Template(build,(String)env,values);
            synchronized(this) { hits++; state="hit"; }
            return result;
        } catch (RuntimeException failure) { note("invalid"); return null; }
    }
    boolean save(Template value) {
        if (value==null || value.build!=build) { note("invalid"); return false; }
        try {
            // Revalidate before writing and replace the complete record atomically.
            Template checked=new Template(value.build,value.environment,value.values);
            SharedPreferences.Editor editor=context.getSharedPreferences(FILE,Context.MODE_PRIVATE).edit().clear()
                    .putInt("schema",1).putLong("build",build).putString("environment",checked.environment);
            for (int i=0;i<KEYS.length;i++) editor.putString(KEYS[i],checked.values[i]);
            if (!editor.commit()) { note("save_failed"); return false; }
            synchronized(this) { writes++; state="saved"; }
            return true;
        } catch (RuntimeException failure) { note("save_failed"); return false; }
    }
    synchronized void note(String value) {
        if (!value.matches("miss|invalid|build_mismatch|environment_mismatch|save_failed|current_config_unavailable|restored|warm|retired|superseded"))
            throw new IllegalArgumentException("invalid_cache_state");
        state=value;
        if (value.matches("invalid|build_mismatch|environment_mismatch|save_failed|current_config_unavailable")) rejected++;
    }
    synchronized JSONObject status() {
        JSONObject result=new JSONObject();
        try { result.put("state",state).put("reads",reads).put("hits",hits).put("writes",writes).put("rejected",rejected); }
        catch (Exception ignored) { }
        return result;
    }
}
