package io.seagull.nx1.display;

/** One decision per completed pair of tests on the same application network. */
final class LinkDecision {
    static final long COOLDOWN = 600000L;
    private int misses;
    private long firstMiss;
    void reset() { misses = 0; }
    String evaluate(String server, String second, boolean mobile, boolean blocked,
                    boolean captive, long now, long lastReport) {
        if (blocked || captive) { reset(); return "restricted"; }
        if ("ok".equals(server)) { reset(); return "ok"; }
        if ("ok".equals(second)) { reset(); return "server_only"; }
        if (!mobile || !pathError(server) || !pathError(second)) {
            reset(); return "inconclusive";
        }
        if (misses == 0 || now - firstMiss > 90000L) {
            firstMiss = now; misses = 1; return "retry";
        }
        if (now - firstMiss < 12000L) return "retry";
        reset();
        return lastReport >= 0 && now >= lastReport && now - lastReport < COOLDOWN
            ? "cooldown" : "report";
    }
    private boolean pathError(String code) {
        return "dns".equals(code) || "timeout".equals(code) || "connect".equals(code) || "route".equals(code);
    }
}
