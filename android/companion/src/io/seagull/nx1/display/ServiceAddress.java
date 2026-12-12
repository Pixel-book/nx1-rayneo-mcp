package io.seagull.nx1.display;

import java.net.URI;
import java.net.URISyntaxException;

final class ServiceAddress {
    /** Saved locally as a connection preference; no network request or credential lookup occurs. */
    static String parse(String input) {
        String value = input.trim();
        if (value.isEmpty()) return "";
        try {
            URI address = new URI(value);
            if (value.length() <= 500 && "https".equalsIgnoreCase(address.getScheme())
                    && address.getHost() != null && address.getRawUserInfo() == null
                    && address.getRawQuery() == null && address.getRawFragment() == null
                    && address.getPort() != 0 && address.getPort() <= 65535) return value;
        } catch (URISyntaxException ignored) {}
        throw new IllegalArgumentException("请填写 HTTPS 服务地址，不含用户名、密码、查询参数或片段。");
    }
}
