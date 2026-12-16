package com.zjh.meetingmemory.core;

import androidx.annotation.NonNull;

import java.util.ArrayList;
import java.util.List;

import okhttp3.Cookie;
import okhttp3.CookieJar;
import okhttp3.HttpUrl;

/** 把服务器会话 Cookie 持久化，并绑定到当前服务器域名。 */
public class CookieStore implements CookieJar {

    private final AppPrefs prefs;

    public CookieStore(AppPrefs prefs) {
        this.prefs = prefs;
    }

    @Override
    public void saveFromResponse(@NonNull HttpUrl url, @NonNull List<Cookie> cookies) {
        if (cookies.isEmpty()) {
            return;
        }
        // 按名称合并：Cloudflare 等中间层也会写 Cookie，
        // 直接覆盖会丢失登录会话 mm_session。
        java.util.LinkedHashMap<String, String> merged = new java.util.LinkedHashMap<>();
        String raw = prefs.cookie();
        if (!raw.isEmpty()) {
            for (String part : raw.split(";")) {
                String item = part.trim();
                int index = item.indexOf('=');
                if (index > 0) {
                    merged.put(item.substring(0, index), item.substring(index + 1));
                }
            }
        }
        for (Cookie cookie : cookies) {
            merged.put(cookie.name(), cookie.value());
        }
        StringBuilder builder = new StringBuilder();
        for (java.util.Map.Entry<String, String> entry : merged.entrySet()) {
            if (builder.length() > 0) {
                builder.append("; ");
            }
            builder.append(entry.getKey()).append('=').append(entry.getValue());
        }
        prefs.setCookie(url.host(), builder.toString());
    }

    @NonNull
    @Override
    public List<Cookie> loadForRequest(@NonNull HttpUrl url) {
        List<Cookie> result = new ArrayList<>();
        String raw = prefs.cookie();
        if (raw.isEmpty() || !allowedHost(url.host())) {
            return result;
        }
        for (String part : raw.split(";")) {
            Cookie cookie = Cookie.parse(url, part.trim());
            if (cookie != null) {
                result.add(cookie);
            }
        }
        return result;
    }

    /** 同一登录态可发送到已配置的内网/外网地址。 */
    private boolean allowedHost(String host) {
        if (host == null || host.isEmpty()) {
            return false;
        }
        if (host.equalsIgnoreCase(prefs.cookieHost())) {
            return true;
        }
        for (String base : prefs.baseUrls()) {
            try {
                String value = new java.net.URI(base).getHost();
                if (value != null && value.equalsIgnoreCase(host)) {
                    return true;
                }
            } catch (Exception ignored) {
            }
        }
        return false;
    }
}
