package com.zjh.meetingmemory.core;

import android.content.Context;
import android.content.SharedPreferences;

import androidx.security.crypto.EncryptedSharedPreferences;
import androidx.security.crypto.MasterKey;

import java.net.URI;

/**
 * 本地配置。会话 Cookie 使用 EncryptedSharedPreferences 保存；
 * 密码从不落盘。
 */
public class AppPrefs {

    private static final String PREFS = "mm_app";
    private static final String SECURE = "mm_app_secure";

    private final SharedPreferences prefs;
    private final SharedPreferences secure;

    public AppPrefs(Context context) {
        Context app = context.getApplicationContext();
        prefs = app.getSharedPreferences(PREFS, Context.MODE_PRIVATE);
        SharedPreferences encrypted;
        try {
            MasterKey key = new MasterKey.Builder(app)
                    .setKeyScheme(MasterKey.KeyScheme.AES256_GCM)
                    .build();
            encrypted = EncryptedSharedPreferences.create(
                    app, SECURE, key,
                    EncryptedSharedPreferences.PrefKeyEncryptionScheme.AES256_SIV,
                    EncryptedSharedPreferences.PrefValueEncryptionScheme.AES256_GCM);
        } catch (Exception ignored) {
            encrypted = app.getSharedPreferences(SECURE + "_fallback", Context.MODE_PRIVATE);
        }
        secure = encrypted;
    }

    public String baseUrl() {
        String value = prefs.getString("base_url", "");
        return value == null ? "" : value.trim();
    }

    public void setBaseUrl(String value) {
        prefs.edit().putString("base_url", normalizeBase(value)).apply();
    }

    public String fallbackBaseUrl() {
        String value = prefs.getString("fallback_base_url", "");
        return value == null ? "" : value.trim();
    }

    public void setFallbackBaseUrl(String value) {
        prefs.edit().putString("fallback_base_url", normalizeBase(value)).apply();
    }

    /** 当前生效的线路：优先内网，连不上时由 ApiClient 自动切到备用地址。 */
    public String activeBaseUrl() {
        String value = prefs.getString("active_base_url", "");
        if (value == null || value.trim().isEmpty()) {
            return baseUrl();
        }
        return value.trim();
    }

    public void setActiveBaseUrl(String value) {
        prefs.edit().putString("active_base_url", normalizeBase(value)).apply();
    }

    public void resetActiveBase() {
        prefs.edit().remove("active_base_url").apply();
    }

    /** 当前线路的另一条候选地址；没有配置备用地址时返回空串。 */
    public String alternateBaseUrl() {
        String active = activeBaseUrl();
        String primary = baseUrl();
        String fallback = fallbackBaseUrl();
        if (active.equalsIgnoreCase(primary)) {
            return fallback;
        }
        if (!fallback.isEmpty() && active.equalsIgnoreCase(fallback)) {
            return primary;
        }
        return fallback.isEmpty() ? "" : fallback;
    }

    /** 已配置的全部服务器地址，用于同时写入 WebView Cookie。 */
    public String[] baseUrls() {
        java.util.LinkedHashSet<String> values = new java.util.LinkedHashSet<>();
        for (String value : new String[]{baseUrl(), fallbackBaseUrl(),
                activeBaseUrl()}) {
            if (value != null && !value.isEmpty()) {
                values.add(value);
            }
        }
        return values.toArray(new String[0]);
    }

    public static String normalizeBase(String raw) {
        String value = raw == null ? "" : raw.trim();
        if (value.isEmpty()) {
            return "";
        }
        if (!value.toLowerCase().startsWith("http://")
                && !value.toLowerCase().startsWith("https://")) {
            // 公网域名默认走 HTTPS（Cloudflare 等反代常要求），
            // 内网 IP / 单机名 / 显式端口默认走 HTTP。
            value = (needsHttps(value) ? "https://" : "http://") + value;
        }
        while (value.endsWith("/")) {
            value = value.substring(0, value.length() - 1);
        }
        return value;
    }

    private static boolean needsHttps(String value) {
        String host = value.split("/", 2)[0];
        if (host.contains(":")) {
            return false;
        }
        if (!host.contains(".")) {
            return false;
        }
        return !host.matches("^\\d{1,3}(\\.\\d{1,3}){3}$");
    }

    public String host() {
        try {
            return new URI(baseUrl()).getHost();
        } catch (Exception e) {
            return "";
        }
    }

    public String username() {
        return prefs.getString("username", "");
    }

    public void setUsername(String value) {
        prefs.edit().putString("username", value == null ? "" : value).apply();
    }

    public String cookie() {
        String value = secure.getString("cookie_value", "");
        return value == null ? "" : value;
    }

    public String cookieHost() {
        return secure.getString("cookie_host", "");
    }

    public void setCookie(String host, String value) {
        secure.edit()
                .putString("cookie_host", host == null ? "" : host)
                .putString("cookie_value", value == null ? "" : value)
                .apply();
    }

    public void clearCookie() {
        secure.edit().remove("cookie_host").remove("cookie_value").apply();
    }

    public boolean isConfigured() {
        return !baseUrl().isEmpty() && !cookie().isEmpty();
    }

    public boolean allowSelfSigned() {
        return prefs.getBoolean("allow_self_signed", false);
    }

    public void setAllowSelfSigned(boolean value) {
        prefs.edit().putBoolean("allow_self_signed", value).apply();
    }

    public boolean autoUpload() {
        return prefs.getBoolean("auto_upload", true);
    }

    public void setAutoUpload(boolean value) {
        prefs.edit().putBoolean("auto_upload", value).apply();
    }

    public boolean wifiOnly() {
        return prefs.getBoolean("wifi_only", true);
    }

    public void setWifiOnly(boolean value) {
        prefs.edit().putBoolean("wifi_only", value).apply();
    }

    public int maxMinutes() {
        return prefs.getInt("max_minutes", 360);
    }

    public void setMaxMinutes(int value) {
        prefs.edit().putInt("max_minutes", value).apply();
    }

    public int keepDays() {
        return prefs.getInt("keep_days", 30);
    }

    public void setKeepDays(int value) {
        prefs.edit().putInt("keep_days", value).apply();
    }

    public String lastProject() {
        return prefs.getString("last_project", "");
    }

    public void setLastProject(String value) {
        prefs.edit().putString("last_project", value == null ? "" : value).apply();
    }

    public String lastTemplate() {
        return prefs.getString("last_template", "");
    }

    public void setLastTemplate(String value) {
        prefs.edit().putString("last_template", value).apply();
    }

    public String lastWebPath() {
        return prefs.getString("last_web_path", "/");
    }

    public void setLastWebPath(String value) {
        prefs.edit().putString("last_web_path", value == null ? "/" : value).apply();
    }

    public String cachedProjects() {
        return prefs.getString("cache_projects", "");
    }

    public void setCachedProjects(String json) {
        prefs.edit().putString("cache_projects", json).apply();
    }

    public String cachedTemplates() {
        return prefs.getString("cache_templates", "");
    }

    public void setCachedTemplates(String json) {
        prefs.edit().putString("cache_templates", json).apply();
    }

    public long lastUpdateCheck() {
        return prefs.getLong("last_update_check", 0L);
    }

    public void setLastUpdateCheck(long value) {
        prefs.edit().putLong("last_update_check", value).apply();
    }
}
