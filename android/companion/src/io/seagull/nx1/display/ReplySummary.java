package io.seagull.nx1.display;

import java.util.List;

final class ReplySummary {
    final String title;
    final String[] lines;

    ReplySummary(List<ReplyInbox.Message> ordered, boolean demo, boolean complete) {
        String scope = demo ? "演示 · " : "微信 · ";
        title = scope + (complete ? "" : "部分结果 · ") + ordered.size() + " 人待回复";
        lines = new String[Math.min(2, ordered.size())];
        for (int i = 0; i < lines.length; i++) {
            String name = ordered.get(i).label;
            String clean = name == null ? "" : name.replaceAll("[\\p{Cc}\\p{Cf}\\p{Z}]+", " ").trim();
            if (clean.isEmpty()) clean = "联系人";
            if (clean.codePointCount(0, clean.length()) > 16) clean = clean.substring(0, clean.offsetByCodePoints(0, 15)) + "…";
            lines[i] = clean;
        }
    }
}
