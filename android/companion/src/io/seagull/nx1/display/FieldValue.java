package io.seagull.nx1.display;

import java.nio.charset.StandardCharsets;
import java.util.Arrays;

final class FieldValue {
    private FieldValue() {}

    static String decodeGuardBytes(byte[] bytes, boolean expected) {
        String text = new String(bytes, StandardCharsets.UTF_8);
        int length = expected ? text.codePointCount(0, text.length()) : text.length();
        if (length > 6000 || !Arrays.equals(bytes, text.getBytes(StandardCharsets.UTF_8))) {
            throw new IllegalArgumentException("invalid_field_input");
        }
        return text;
    }

    static void requireGuard(String guard, boolean hasValue, boolean hasExpected) {
        boolean checkOnly = "check_equals".equals(guard);
        boolean needsExpected = checkOnly || "equals".equals(guard);
        if ((!needsExpected && !"empty".equals(guard)) || hasExpected != needsExpected || hasValue == checkOnly) {
            throw new IllegalArgumentException("invalid_field_guard");
        }
    }

    static void requireUnique(boolean guarded, boolean incomplete, int matches) {
        if (guarded && incomplete) throw new IllegalStateException("field_tree_incomplete");
        if (matches != 1) throw new IllegalStateException("field_not_unique");
    }

    static boolean matches(CharSequence text, CharSequence hint, boolean showingHint, String expected) {
        if (!expected.isEmpty()) return !showingHint && text != null && expected.contentEquals(text);
        if (text == null) return showingHint;
        if (text.length() == 0) return true;
        return showingHint && (hint == null || hint.length() == 0 || hint.toString().contentEquals(text));
    }
}
