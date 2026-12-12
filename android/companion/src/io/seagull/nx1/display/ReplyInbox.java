package io.seagull.nx1.display;

import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.HashMap;
import java.util.List;
import java.util.Map;

/** One-to-one conversations. Read receipts are independent from who spoke last. */
final class ReplyInbox {
    static final String DEMO = "demo.local.v1";

    static final class Message {
        final String peer, label, text;
        final long time, sequence;
        final boolean mine, read;

        Message(String peer, String label, String text, long time, long sequence, boolean mine, boolean read) {
            this.peer = peer;
            this.label = label;
            this.text = text;
            this.time = time;
            this.sequence = sequence;
            this.mine = mine;
            this.read = read;
        }
    }

    static List<Message> samples() {
        // Synthetic, immutable conversation IDs. Times are local display examples only.
        return Arrays.asList(
                new Message("demo-lin", "示例联系人A", "合成示例消息A。", 1784599200000L, 1, false, true),
                new Message("demo-zhou", "示例联系人B", "合成示例消息B。", 1784603100000L, 3, false, false),
                new Message("demo-zhou", "示例联系人B", "合成示例消息C。", 1784598000000L, 2, false, true),
                new Message("demo-chen", "示例联系人C", "合成示例消息D。", 1784596800000L, 4, false, true),
                new Message("demo-chen", "示例联系人C", "合成示例回复。", 1784604000000L, 5, true, true));
    }

    static List<Message> waiting(List<Message> messages) {
        Map<String, Message> latest = new HashMap<>();
        for (Message message : messages) {
            if (message == null || message.peer == null || message.peer.isEmpty()) continue;
            Message prior = latest.get(message.peer);
            if (prior == null || message.time > prior.time
                    || (message.time == prior.time && (message.sequence > prior.sequence
                    || (message.sequence == prior.sequence && message.mine && !prior.mine)))) {
                latest.put(message.peer, message);
            }
        }
        List<Message> peers = new ArrayList<>();
        for (Message message : latest.values()) {
            if (!message.mine) peers.add(message);
        }
        Collections.sort(peers, (a, b) -> {
            int timeOrder = Long.compare(b.time, a.time);
            return timeOrder != 0 ? timeOrder : a.peer.compareTo(b.peer);
        });
        return peers;
    }

    static String draftKey(String account, String peer) {
        if (account.isEmpty() || peer.isEmpty()) throw new IllegalArgumentException("missing conversation identity");
        return "draft." + account.length() + "." + account + "." + peer;
    }
}
