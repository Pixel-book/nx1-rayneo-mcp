package io.seagull.nx1.display;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.graphics.Rect;
import android.hardware.display.DisplayManager;
import android.os.Bundle;
import android.os.SystemClock;
import android.util.Base64;
import android.view.Display;
import android.view.accessibility.AccessibilityNodeInfo;
import android.view.accessibility.AccessibilityWindowInfo;

import java.nio.charset.StandardCharsets;
import java.util.List;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

// Display selection and accessibility traversal adapted from OpenMinis/scrcpy-skilled UiDump (MIT).
public final class SnapshotReceiver extends BroadcastReceiver {
    private static final String ACTION = "io.seagull.nx1.display.SNAPSHOT";
    private static final String FILL = "io.seagull.nx1.display.FILL";
    private static final String PICKER = "io.seagull.nx1.display.NOTE_PICKER";
    private static final String DOCUMENTS = "com.google.android.documentsui";
    private static final ExecutorService READER = Executors.newSingleThreadExecutor();

    @Override public void onReceive(Context context, Intent intent) {
        String action = intent.getAction();
        if ((!ACTION.equals(action) && !FILL.equals(action) && !PICKER.equals(action)) || !isOrderedBroadcast()) return;
        int displayId = intent.getIntExtra("display", -1);
        String target = intent.getStringExtra("package");
        PendingResult pending = goAsync();
        READER.execute(() -> {
            try {
                JSONObject snapshot;
                if (PICKER.equals(action)) {
                    snapshot = findNoteInPicker(context, displayId, intent.getStringExtra("filename"));
                } else {
                    if (!"com.rayneo.venus.pub".equals(target)) throw new IllegalArgumentException("package_denied");
                    snapshot = FILL.equals(action) ? fill(context, displayId, target, intent)
                            : snapshot(context, displayId, target);
                }
                pending.setResultData(Base64.encodeToString(snapshot.toString().getBytes(StandardCharsets.UTF_8),
                        Base64.NO_WRAP));
                pending.setResultCode(0);
            } catch (Exception e) {
                pending.setResultCode(1);
                String reason = e.getMessage();
                if (FILL.equals(action) && intent.hasExtra("guard") && (reason == null || !reason.matches(
                        "package_denied|virtual_display_missing|accessibility_disconnected|invalid_field_(guard|input|length)"
                        + "|virtual_window_missing|field_not_unique|field_tree_incomplete|field_precondition_failed|set_text_rejected|field_readback_unconfirmed"))) {
                    reason = "field_guard_unconfirmed";
                }
                pending.setResultData(reason);
            } finally {
                pending.finish();
            }
        });
    }

    private static UiService checkedService(Context context, int displayId) {
        Display display = context.getSystemService(DisplayManager.class).getDisplay(displayId);
        if (displayId <= Display.DEFAULT_DISPLAY || display == null || !"scrcpy".equals(display.getName())) {
            throw new IllegalArgumentException("virtual_display_missing");
        }
        UiService service = UiService.instance;
        if (service == null) throw new IllegalStateException("accessibility_disconnected");
        return service;
    }

    private static JSONObject snapshot(Context context, int displayId, String target) throws JSONException {
        UiService service = checkedService(context, displayId);
        JSONArray nodes = new JSONArray();
        List<AccessibilityWindowInfo> windows = service.getWindowsOnAllDisplays().get(displayId);
        int[] visited = {0};
        int matchingWindows = 0;
        if (windows != null) {
            for (AccessibilityWindowInfo window : windows) {
                AccessibilityNodeInfo root = window.getRoot();
                if (root != null) {
                    try {
                        if (root.getPackageName() != null && target.contentEquals(root.getPackageName())) {
                            matchingWindows++;
                            walk(root, target, nodes, -1, 0, visited);
                        }
                    } finally {
                        root.recycle();
                    }
                }
                window.recycle();
            }
        }
        return new JSONObject().put("display", displayId).put("package", target)
                .put("windows", matchingWindows).put("nodes", nodes).put("truncated", visited[0] >= 450);
    }

    private static void walk(AccessibilityNodeInfo node, String target, JSONArray nodes, int parent,
                             int depth, int[] visited) throws JSONException {
        if (node.getPackageName() == null || !target.contentEquals(node.getPackageName())
                || depth >= 25 || visited[0] >= 450 || nodes.length() >= 150) return;
        visited[0]++;
        Rect bounds = new Rect();
        node.getBoundsInScreen(bounds);
        String label = node.isPassword() || node.isEditable() ? "" : clip(node.getText());
        String desc = node.isPassword() || node.isEditable() ? "" : clip(node.getContentDescription());
        String id = clip(node.getViewIdResourceName());
        int ancestor = parent;
        if (node.isVisibleToUser() && !bounds.isEmpty()
                && (!label.isEmpty() || !desc.isEmpty() || !id.isEmpty() || node.isClickable() || node.isEditable())) {
            ancestor = nodes.length();
            nodes.put(new JSONObject().put("parent", parent).put("text", label).put("desc", desc)
                    .put("id", id).put("clickable", node.isClickable() && node.isEnabled())
                    .put("editable", node.isEditable() && node.isEnabled() && !node.isPassword())
                    .put("class", clip(node.getClassName()))
                    .put("x", bounds.centerX()).put("y", bounds.centerY()));
        }
        for (int i = 0; i < node.getChildCount() && visited[0] < 450 && nodes.length() < 150; i++) {
            AccessibilityNodeInfo child = node.getChild(i);
            if (child == null) continue;
            try { walk(child, target, nodes, ancestor, depth + 1, visited); }
            finally { child.recycle(); }
        }
    }

    private static String clip(CharSequence value) {
        return value == null ? "" : value.subSequence(0, Math.min(value.length(), 160)).toString();
    }

    private static JSONObject findNoteInPicker(Context context, int displayId, String filename) throws JSONException {
        if (filename == null || !filename.matches("[\\p{L}\\p{N} _()（）-]{1,60}-[0-9a-f]{12}\\.txt")) {
            throw new IllegalArgumentException("invalid_note_filename");
        }
        JSONObject view = snapshot(context, displayId, DOCUMENTS);
        JSONArray nodes = view.getJSONArray("nodes");
        JSONArray choices = new JSONArray();
        java.util.Set<String> seen = new java.util.HashSet<>();
        for (int index = 0; index < nodes.length(); index++) {
            JSONObject row = nodes.getJSONObject(index);
            String purpose = pickerPurpose(row.getString("text"), filename);
            if (purpose.isEmpty()) purpose = pickerPurpose(row.getString("desc"), filename);
            if (purpose.isEmpty()) continue;
            int parent = row.getInt("parent");
            while (!row.getBoolean("clickable") && parent >= 0) {
                row = nodes.getJSONObject(parent);
                parent = row.getInt("parent");
            }
            if (!row.getBoolean("clickable")) continue;
            int x = row.getInt("x"), y = row.getInt("y");
            if (seen.add(purpose + ":" + x + ":" + y)) {
                choices.put(new JSONObject().put("purpose", purpose).put("x", x).put("y", y));
            }
        }
        return new JSONObject().put("display", displayId).put("picker_windows", view.getInt("windows"))
                .put("choices", choices);
    }

    private static String pickerPurpose(String label, String filename) {
        if (filename.equals(label)) return "note";
        if ("NX1-RAYNEO".equals(label)) return "folder";
        if ("下载".equals(label) || "下载内容".equals(label) || "Downloads".equals(label)) return "downloads";
        if ("显示根目录".equals(label) || "显示根目录菜单".equals(label) || "Show roots".equals(label)
                || "打开导航抽屉".equals(label)) return "roots";
        return "";
    }

    private static JSONObject fill(Context context, int displayId, String target, Intent intent) throws JSONException {
        UiService service = checkedService(context, displayId);
        boolean guarded = intent.hasExtra("guard");
        String guard = intent.getStringExtra("guard");
        boolean checkOnly = "check_equals".equals(guard);
        boolean replace = "equals".equals(guard);
        if (guarded) FieldValue.requireGuard(guard, intent.hasExtra("value"), intent.hasExtra("expected"));
        String expected = replace || checkOnly ? guardText(intent.getStringExtra("expected"), true) : "";
        if ((replace || checkOnly) && expected.isEmpty()) throw new IllegalArgumentException("invalid_field_guard");
        int x = intent.getIntExtra("x", -1), y = intent.getIntExtra("y", -1);
        if (x < 0 || y < 0 || x >= 540 || y >= 1168) {
            throw new IllegalArgumentException("invalid_field_input");
        }
        String value = null;
        if (!checkOnly) {
            String encoded = intent.getStringExtra("value");
            if (encoded == null || encoded.length() > 32_000) throw new IllegalArgumentException("invalid_field_input");
            value = guarded ? guardText(encoded, false) : new String(Base64.decode(encoded, Base64.NO_WRAP), StandardCharsets.UTF_8);
            if ((value.isEmpty() && !replace) || value.length() > 6000) throw new IllegalArgumentException("invalid_field_length");
        }
        List<AccessibilityWindowInfo> windows = service.getWindowsOnAllDisplays().get(displayId);
        if (windows == null) throw new IllegalStateException("virtual_window_missing");
        List<AccessibilityNodeInfo> found = new java.util.ArrayList<>();
        int[] visited = {0};
        boolean[] incomplete = {false};
        try {
            for (AccessibilityWindowInfo window : windows) {
                AccessibilityNodeInfo root = window.getRoot();
                if (root != null) {
                    try { findEditable(root, target, x, y, found, 0, visited, incomplete); }
                    finally { root.recycle(); }
                } else incomplete[0] = true;
                window.recycle();
            }
            FieldValue.requireUnique(guarded, incomplete[0], found.size());
            AccessibilityNodeInfo field = found.get(0);
            if (guarded && (!refreshField(field, target, displayId) || !editableAt(field, x, y) || !matchesField(field, expected))) {
                throw new IllegalStateException("field_precondition_failed");
            }
            if (checkOnly) return new JSONObject().put("display", displayId).put("matched", true);
            Bundle args = new Bundle();
            args.putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE, value);
            if (!field.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, args)) {
                throw new IllegalStateException("set_text_rejected");
            }
            JSONObject result = new JSONObject().put("display", displayId).put("changed", true);
            if (guarded) {
                for (int i = 0; i < 4; i++) {
                    if (i > 0) SystemClock.sleep(60);
                    if (!refreshField(field, target, displayId)) break;
                    if (matchesField(field, value)) return result.put("readback", true);
                }
                throw new IllegalStateException("field_readback_unconfirmed");
            }
            return result;
        } finally {
            for (AccessibilityNodeInfo node : found) node.recycle();
        }
    }

    private static String guardText(String encoded, boolean expected) {
        if (encoded == null || encoded.length() > 32000) throw new IllegalArgumentException("invalid_field_input");
        byte[] bytes = Base64.decode(encoded, Base64.NO_WRAP);
        return FieldValue.decodeGuardBytes(bytes, expected);
    }

    private static boolean matchesField(AccessibilityNodeInfo field, String expected) {
        return FieldValue.matches(field.getText(), field.getHintText(), field.isShowingHintText(), expected);
    }

    private static boolean refreshField(AccessibilityNodeInfo field, String pkg, int displayId) {
        if (!field.refresh() || field.getPackageName() == null || !pkg.contentEquals(field.getPackageName())
                || !field.isVisibleToUser() || !field.isEditable() || !field.isEnabled() || field.isPassword()) return false;
        AccessibilityWindowInfo window = field.getWindow();
        if (window == null) return false;
        try { return window.getDisplayId() == displayId; }
        finally { window.recycle(); }
    }

    private static boolean editableAt(AccessibilityNodeInfo node, int x, int y) {
        Rect rect = new Rect();
        node.getBoundsInScreen(rect);
        return node.isVisibleToUser() && node.isEditable() && node.isEnabled() && !node.isPassword()
                && rect.centerX() == x && rect.centerY() == y;
    }

    private static void findEditable(AccessibilityNodeInfo node, String pkg, int x, int y,
                                     List<AccessibilityNodeInfo> found, int depth, int[] visited, boolean[] incomplete) {
        if (node.getPackageName() == null) {
            incomplete[0] = true;
            return;
        }
        if (!pkg.contentEquals(node.getPackageName())) return;
        if (depth >= 25 || visited[0] >= 450) {
            incomplete[0] = true;
            return;
        }
        visited[0]++;
        if (editableAt(node, x, y)) found.add(AccessibilityNodeInfo.obtain(node));
        for (int i = 0; i < node.getChildCount(); i++) {
            if (visited[0] >= 450) {
                incomplete[0] = true;
                break;
            }
            AccessibilityNodeInfo child = node.getChild(i);
            if (child == null) {
                incomplete[0] = true;
                continue;
            }
            try { findEditable(child, pkg, x, y, found, depth + 1, visited, incomplete); }
            finally { child.recycle(); }
        }
    }
}
