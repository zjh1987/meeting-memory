package com.zjh.meetingmemory.core;

import android.content.Context;

import androidx.annotation.NonNull;

import org.json.JSONObject;

import java.io.File;
import java.io.IOException;
import java.security.MessageDigest;
import java.security.SecureRandom;
import java.security.cert.X509Certificate;
import java.util.Map;
import java.util.concurrent.TimeUnit;

import javax.net.ssl.SSLContext;
import javax.net.ssl.SSLSocketFactory;
import javax.net.ssl.TrustManager;
import javax.net.ssl.X509TrustManager;

import okhttp3.Call;
import okhttp3.FormBody;
import okhttp3.HttpUrl;
import okhttp3.MediaType;
import okhttp3.MultipartBody;
import okhttp3.OkHttpClient;
import okhttp3.Request;
import okhttp3.RequestBody;
import okhttp3.Response;
import okio.BufferedSink;
import okio.Okio;
import okio.Source;

public final class ApiClient {

    public interface ApiCallback {
        void onResponse(int code, String body);

        void onFailure(IOException error);
    }

    public interface ProgressListener {
        void onProgress(int percent);
    }

    public static class TestResult {
        public boolean ok;
        public long latencyMs;
        public String message = "";
        public String fingerprint = "";
    }

    public static class LoginResult {
        public boolean ok;
        public int code;
        public String message = "";
        public String baseUrl = "";
    }

    private static volatile ApiClient instance;

    private final AppPrefs prefs;
    private final OkHttpClient client;

    public static ApiClient get(Context context) {
        ApiClient local = instance;
        if (local == null) {
            synchronized (ApiClient.class) {
                local = instance;
                if (local == null) {
                    local = new ApiClient(context.getApplicationContext());
                    instance = local;
                }
            }
        }
        return local;
    }

    public static void reset() {
        instance = null;
    }

    private ApiClient(Context context) {
        prefs = new AppPrefs(context);
        client = buildClient(context, prefs.allowSelfSigned());
    }

    public String baseUrl() {
        return prefs.activeBaseUrl();
    }

    private Request retarget(Request request) {
        String target = prefs.alternateBaseUrl();
        if (target == null || target.isEmpty()) {
            return null;
        }
        HttpUrl alternate = HttpUrl.parse(target);
        if (alternate == null) {
            return null;
        }
        HttpUrl original = request.url();
        HttpUrl next = original.newBuilder()
                .scheme(alternate.scheme())
                .host(alternate.host())
                .port(alternate.port())
                .build();
        synchronized (this) {
            prefs.setActiveBaseUrl(target);
        }
        return request.newBuilder().url(next).build();
    }

    private static final java.util.Set<Integer> FAILOVER_CODES =
            new java.util.HashSet<>(java.util.Arrays.asList(401, 502, 503, 504));

    private Response executeWithFailover(Request request) throws IOException {
        Response response = null;
        try {
            response = client.newCall(request).execute();
            if (FAILOVER_CODES.contains(response.code())) {
                Request retried = retarget(request);
                if (retried != null) {
                    response.close();
                    return client.newCall(retried).execute();
                }
            }
            return response;
        } catch (IOException first) {
            if (response != null) {
                response.close();
            }
            Request retried = retarget(request);
            if (retried == null) {
                throw first;
            }
            return client.newCall(retried).execute();
        }
    }

    public OkHttpClient http() {
        return client;
    }

    public void get(String path, ApiCallback callback) {
        HttpUrl url = HttpUrl.parse(baseUrl() + path);
        if (url == null) {
            callback.onFailure(new IOException("服务器地址无效"));
            return;
        }
        Request request = new Request.Builder()
                .url(url)
                .header("Accept", "application/json")
                .get()
                .build();
        enqueue(request, callback);
    }

    public Response getSync(String path) throws IOException {
        HttpUrl url = HttpUrl.parse(baseUrl() + path);
        if (url == null) {
            throw new IOException("服务器地址无效");
        }
        Request request = new Request.Builder()
                .url(url)
                .header("Accept", "application/json")
                .get()
                .build();
        return executeWithFailover(request);
    }

    public void postForm(String path, Map<String, String> fields, ApiCallback callback) {
        HttpUrl url = HttpUrl.parse(baseUrl() + path);
        if (url == null) {
            callback.onFailure(new IOException("服务器地址无效"));
            return;
        }
        FormBody.Builder body = new FormBody.Builder();
        for (Map.Entry<String, String> entry : fields.entrySet()) {
            body.add(entry.getKey(), entry.getValue());
        }
        Request request = new Request.Builder().url(url).post(body.build()).build();
        enqueue(request, callback);
    }

    private void enqueue(Request request, ApiCallback callback) {
        enqueue(request, callback, true);
    }

    private void enqueue(Request request, ApiCallback callback,
                         boolean allowFailover) {
        client.newCall(request).enqueue(new okhttp3.Callback() {
            @Override
            public void onFailure(@NonNull Call call, @NonNull IOException e) {
                if (allowFailover) {
                    Request retried = retarget(request);
                    if (retried != null) {
                        enqueue(retried, callback, false);
                        return;
                    }
                }
                callback.onFailure(e);
            }

            @Override
            public void onResponse(@NonNull Call call, @NonNull Response response) {
                if (allowFailover && FAILOVER_CODES.contains(response.code())) {
                    Request retried = retarget(request);
                    if (retried != null) {
                        response.close();
                        enqueue(retried, callback, false);
                        return;
                    }
                }
                try (Response resp = response) {
                    String body = resp.body() == null ? "" : resp.body().string();
                    callback.onResponse(resp.code(), body);
                } catch (IOException e) {
                    callback.onFailure(e);
                }
            }
        });
    }

    public Response uploadSync(File file, String title, String project,
                               String templateKey, String recordedAt,
                               String clientKey, ProgressListener listener)
            throws IOException {
        HttpUrl url = HttpUrl.parse(baseUrl() + "/api/meetings");
        if (url == null) {
            throw new IOException("服务器地址无效");
        }
        MediaType type = MediaType.parse("audio/wav");
        RequestBody fileBody = new ProgressRequestBody(file, type, listener);
        MultipartBody.Builder multipart = new MultipartBody.Builder()
                .setType(MultipartBody.FORM)
                .addFormDataPart("file", file.getName(), fileBody)
                .addFormDataPart("title", title)
                .addFormDataPart("project_name", project)
                .addFormDataPart("template_key", templateKey);
        if (recordedAt != null && !recordedAt.isEmpty()) {
            multipart.addFormDataPart("recorded_at", recordedAt);
        }
        // 稳定标识：重传时服务端据此复用已有会议，不再生成重复记录。
        if (clientKey != null && !clientKey.isEmpty()) {
            multipart.addFormDataPart("client_key", clientKey);
        }
        Request request = new Request.Builder().url(url).post(multipart.build()).build();
        return executeWithFailover(request);
    }

    public Response uploadVoiceprint(File file, String name) throws IOException {
        HttpUrl url = HttpUrl.parse(baseUrl() + "/api/speakers");
        if (url == null) {
            throw new IOException("服务器地址无效");
        }
        RequestBody fileBody = RequestBody.create(
                file, MediaType.parse("audio/wav"));
        MultipartBody body = new MultipartBody.Builder()
                .setType(MultipartBody.FORM)
                .addFormDataPart("name", name)
                .addFormDataPart("samples", file.getName(), fileBody)
                .build();
        Request request = new Request.Builder().url(url).post(body).build();
        return executeWithFailover(request);
    }

    /** 单次请求体上限（Cloudflare 等网关限制 100 MB），超过则分片上传。 */
    public static final long CHUNK_SIZE = 4L * 1024 * 1024;
    public static final long CHUNK_THRESHOLD = 32L * 1024 * 1024;

    public static boolean shouldChunk(long size) {
        return size > CHUNK_THRESHOLD;
    }

    public static int chunkCount(long size) {
        return (int) ((size + CHUNK_SIZE - 1) / CHUNK_SIZE);
    }

    /** 上传一个分片；offset/length 指定文件区间，避免整文件读入内存。 */
    public Response uploadChunkSync(File file, long offset, long length,
                                    String uploadId, int index, int total,
                                    String filename,
                                    ProgressListener listener) throws IOException {
        HttpUrl url = HttpUrl.parse(baseUrl() + "/api/meetings/chunk");
        if (url == null) {
            throw new IOException("服务器地址无效");
        }
        RequestBody chunk = new RangeRequestBody(file, offset, length, listener);
        MultipartBody body = new MultipartBody.Builder()
                .setType(MultipartBody.FORM)
                .addFormDataPart("upload_id", uploadId)
                .addFormDataPart("index", String.valueOf(index))
                .addFormDataPart("total", String.valueOf(total))
                .addFormDataPart("filename", filename)
                .addFormDataPart("file", filename, chunk)
                .build();
        Request request = new Request.Builder().url(url).post(body).build();
        return executeWithFailover(request);
    }

    public Response completeUploadSync(String uploadId, int total,
                                       String filename, String title,
                                       String project, String templateKey,
                                       String recordedAt, String clientKey)
            throws IOException {
        HttpUrl url = HttpUrl.parse(baseUrl() + "/api/meetings/complete");
        if (url == null) {
            throw new IOException("服务器地址无效");
        }
        FormBody.Builder form = new FormBody.Builder()
                .add("upload_id", uploadId)
                .add("total", String.valueOf(total))
                .add("filename", filename)
                .add("title", title)
                .add("project_name", project)
                .add("template_key", templateKey);
        if (recordedAt != null && !recordedAt.isEmpty()) {
            form.add("recorded_at", recordedAt);
        }
        if (clientKey != null && !clientKey.isEmpty()) {
            form.add("client_key", clientKey);
        }
        Request request = new Request.Builder().url(url).post(form.build()).build();
        return executeWithFailover(request);
    }

    public static TestResult testConnection(Context context, String baseUrl,
                                            boolean trustAll) {
        TestResult result = new TestResult();
        String base = AppPrefs.normalizeBase(baseUrl);
        HttpUrl url = HttpUrl.parse(base + "/healthz");
        if (url == null) {
            result.message = "地址格式不正确";
            return result;
        }
        OkHttpClient probe = buildClient(context.getApplicationContext(), trustAll)
                .newBuilder()
                .connectTimeout(8, TimeUnit.SECONDS)
                .readTimeout(8, TimeUnit.SECONDS)
                .build();
        Request request = new Request.Builder().url(url).get().build();
        long started = System.currentTimeMillis();
        try (Response response = probe.newCall(request).execute()) {
            result.latencyMs = System.currentTimeMillis() - started;
            String body = response.body() == null ? "" : response.body().string();
            boolean ours = false;
            try {
                ours = new JSONObject(body).optBoolean("ok", false);
            } catch (Exception ignored) {
            }
            result.ok = response.isSuccessful() && ours;
            if (!response.isSuccessful()) {
                result.message = "服务器返回 " + response.code() + " · "
                        + errorMessage(body, "请检查服务是否启动");
            } else if (!ours) {
                result.message = "该地址可以访问，但不是会议记忆服务"
                        + "（可能填成了同一台服务器上的其他应用）";
            } else {
                result.message = "连接成功 · " + result.latencyMs + " ms";
            }
            if (response.handshake() != null
                    && !response.handshake().peerCertificates().isEmpty()) {
                java.security.cert.Certificate cert =
                        response.handshake().peerCertificates().get(0);
                if (cert instanceof X509Certificate) {
                    result.fingerprint = sha256(cert.getEncoded());
                }
            }
        } catch (Exception e) {
            result.message = friendlyError(e);
        }
        return result;
    }

    public static LoginResult login(Context context, String baseUrl, String fallbackUrl,
                                    String username, String password, boolean trustAll) {
        return login(context, baseUrl, fallbackUrl, username, password, trustAll, false);
    }

    /**
     * @param preferFallback 移动数据网络下先用外网地址，避免内网地址空等超时。
     */
    public static LoginResult login(Context context, String baseUrl, String fallbackUrl,
                                    String username, String password, boolean trustAll,
                                    boolean preferFallback) {
        LoginResult result = new LoginResult();
        String primary = AppPrefs.normalizeBase(baseUrl);
        String fallback = AppPrefs.normalizeBase(fallbackUrl);
        java.util.LinkedHashSet<String> candidates = new java.util.LinkedHashSet<>();
        if (preferFallback && !fallback.isEmpty()) {
            candidates.add(fallback);
        }
        if (!primary.isEmpty()) {
            candidates.add(primary);
        }
        if (!fallback.isEmpty()) {
            candidates.add(fallback);
        }
        if (candidates.isEmpty()) {
            result.message = "请填写服务器地址";
            return result;
        }
        AppPrefs prefs = new AppPrefs(context);
        prefs.clearCookie();
        // 关闭自动跳转：反向代理把 HTTP 302 到 HTTPS 时，自动跳转会退化成 GET，
        // 账号密码随之丢失，必须自己重新 POST。
        OkHttpClient loginClient = buildClient(context.getApplicationContext(), trustAll)
                .newBuilder()
                .followRedirects(false)
                .followSslRedirects(false)
                .build();
        RequestBody form = new FormBody.Builder()
                .add("username", username)
                .add("password", password)
                .build();
        boolean authFailed = false;
        boolean rateLimited = false;
        java.util.List<String> failures = new java.util.ArrayList<>();
        boolean hasFallback = candidates.size() > 1;
        for (String base : candidates) {
            String label;
            if (!hasFallback) {
                label = "服务器地址";
            } else if (base.equals(primary)) {
                label = "内网地址";
            } else {
                label = "外网地址";
            }
            label = label + " " + base;
            HttpUrl loginUrl = HttpUrl.parse(base + "/login");
            if (loginUrl == null) {
                failures.add(label + "：地址格式不正确");
                continue;
            }
            try (Response response = postLogin(loginClient, loginUrl, form)) {
                result.code = response.code();
                String body = response.body() == null ? "" : response.body().string();
                if (response.code() == 401) {
                    // 内网地址也可能被其他设备占用而返回 401，继续尝试另一条线路。
                    authFailed = true;
                    failures.add(label + "：账号或密码不正确");
                    continue;
                }
                if (response.code() == 404 || response.code() == 405) {
                    failures.add(label + "：该地址不是会议记忆服务（HTTP "
                            + response.code() + "），请检查是否填成了其他应用");
                    continue;
                }
                if (response.code() == 429) {
                    rateLimited = true;
                    failures.add(label + "：登录尝试过于频繁");
                    continue;
                }
                if (!response.isSuccessful()) {
                    failures.add(label + "：" + errorMessage(body,
                            "登录失败（HTTP " + response.code() + "）"));
                    continue;
                }
                if (prefs.cookie().isEmpty()) {
                    failures.add(label + "：服务器没有返回登录会话");
                    continue;
                }
                String effective = baseOf(response.request().url());
                HttpUrl probeUrl = HttpUrl.parse(effective + "/api/projects");
                if (probeUrl == null) {
                    failures.add(label + "：地址格式不正确");
                    continue;
                }
                Request probe = new Request.Builder()
                        .url(probeUrl)
                        .header("Accept", "application/json")
                        .get()
                        .build();
                try (Response check = loginClient.newCall(probe).execute()) {
                    if (check.code() == 401) {
                        prefs.clearCookie();
                        failures.add(label + "：登录后校验失败");
                        continue;
                    }
                    if (!check.isSuccessful()) {
                        prefs.clearCookie();
                        failures.add(label + "：服务器返回 " + check.code());
                        continue;
                    }
                }
                prefs.setBaseUrl(primary.isEmpty() ? base : primary);
                prefs.setFallbackBaseUrl(fallback);
                prefs.setActiveBaseUrl(effective);
                prefs.setUsername(username);
                prefs.setAllowSelfSigned(trustAll);
                result.ok = true;
                result.baseUrl = effective;
                return result;
            } catch (Exception e) {
                failures.add(label + "：" + friendlyError(e));
            }
        }
        if (authFailed) {
            result.message = "账号或密码不正确";
            result.code = 401;
            return result;
        }
        if (rateLimited) {
            result.message = "登录尝试过于频繁，请稍后再试";
            return result;
        }
        result.message = failures.isEmpty()
                ? "无法连接服务器"
                : android.text.TextUtils.join("\n", failures);
        return result;
    }

    /**
     * 手动跟随登录跳转。
     * 只有“跳回登录端点”（反向代理 HTTP→HTTPS）才保留表单重新 POST；
     * 登录成功后的跳转（例如 Location: /）按浏览器语义改用 GET，
     * 否则会把账号密码 POST 到首页，得到 405 Method Not Allowed。
     */
    private static Response postLogin(OkHttpClient client, HttpUrl url,
                                      RequestBody form) throws IOException {
        Response response = client.newCall(
                new Request.Builder().url(url).post(form).build()).execute();
        boolean repostAllowed = true;
        for (int hop = 0; hop < 3; hop++) {
            int code = response.code();
            if (code != 301 && code != 302 && code != 303
                    && code != 307 && code != 308) {
                return response;
            }
            String location = response.header("Location");
            if (location == null || location.isEmpty()) {
                return response;
            }
            HttpUrl next = response.request().url().resolve(location);
            response.close();
            if (next == null) {
                throw new IOException("登录跳转地址无效");
            }
            Request.Builder builder = new Request.Builder().url(next);
            if (repostAllowed && next.encodedPath().endsWith("/login")) {
                builder.post(form);
            } else {
                builder.get();
            }
            repostAllowed = false;
            response = client.newCall(builder.build()).execute();
        }
        return response;
    }

    /** 取 http(s)://host[:port]，用于后续接口请求。 */
    private static String baseOf(HttpUrl url) {
        boolean defaultPort = (url.isHttps() && url.port() == 443)
                || (!url.isHttps() && url.port() == 80);
        return url.scheme() + "://" + url.host()
                + (defaultPort ? "" : ":" + url.port());
    }

    public static String errorMessage(String body, String fallback) {
        if (body != null && !body.isEmpty()) {
            try {
                JSONObject json = new JSONObject(body);
                JSONObject error = json.optJSONObject("error");
                if (error != null) {
                    String message = error.optString("message", "");
                    if (!message.isEmpty()) {
                        return message;
                    }
                }
            } catch (Exception ignored) {
                // HTML 错误页不直接展示给用户。
            }
        }
        return fallback;
    }

    /** 上传前先确认哪条线路可达：内网不通时自动切到外网地址。 */
    public String reachableBase() {
        String active = prefs.activeBaseUrl();
        if (reachable(active)) {
            return active;
        }
        String alternate = prefs.alternateBaseUrl();
        if (!alternate.isEmpty() && reachable(alternate)) {
            prefs.setActiveBaseUrl(alternate);
            return alternate;
        }
        return active;
    }

    private boolean reachable(String base) {
        HttpUrl url = HttpUrl.parse(base + "/healthz");
        if (url == null) {
            return false;
        }
        OkHttpClient probe = client.newBuilder()
                .connectTimeout(4, TimeUnit.SECONDS)
                .readTimeout(4, TimeUnit.SECONDS)
                .build();
        Request request = new Request.Builder().url(url).get().build();
        try (Response response = probe.newCall(request).execute()) {
            return response.isSuccessful();
        } catch (IOException error) {
            return false;
        }
    }

    public static String friendlyError(Exception error) {
        String message = error.getMessage() == null ? "" : error.getMessage();
        String lower = message.toLowerCase();
        if (error instanceof java.net.UnknownHostException
                || lower.contains("unable to resolve host")) {
            return "找不到服务器域名，请检查地址拼写或当前网络是否能解析该域名。";
        }
        if (error instanceof javax.net.ssl.SSLHandshakeException
                || lower.contains("trust anchor")
                || lower.contains("sslhandshake")) {
            return "证书校验失败。若服务器使用自签 HTTPS，请在登录页勾选“信任自签证书”。";
        }
        if (lower.contains("failed to connect") || lower.contains("connectexception")
                || lower.contains("timeout") || lower.contains("timed out")) {
            return "无法连接服务器，请检查地址、端口与网络。";
        }
        if (lower.contains("enetunreach") || lower.contains("network is unreachable")) {
            return "当前网络不可达，请检查网络或改用外网地址。";
        }
        return message.isEmpty() ? "网络请求失败" : message;
    }

    public static OkHttpClient buildClient(Context context, boolean trustAll) {
        AppPrefs prefs = new AppPrefs(context);
        OkHttpClient.Builder builder = new OkHttpClient.Builder()
                .cookieJar(new CookieStore(prefs))
                .connectTimeout(15, TimeUnit.SECONDS)
                .readTimeout(60, TimeUnit.SECONDS)
                .writeTimeout(0, TimeUnit.SECONDS)
                .callTimeout(0, TimeUnit.SECONDS)
                .retryOnConnectionFailure(true);
        if (trustAll) {
            try {
                final X509TrustManager manager = new X509TrustManager() {
                    @Override
                    public void checkClientTrusted(X509Certificate[] chain, String authType) {
                    }

                    @Override
                    public void checkServerTrusted(X509Certificate[] chain, String authType) {
                    }

                    @Override
                    public X509Certificate[] getAcceptedIssuers() {
                        return new X509Certificate[0];
                    }
                };
                SSLContext ssl = SSLContext.getInstance("TLS");
                ssl.init(null, new TrustManager[]{manager}, new SecureRandom());
                SSLSocketFactory factory = ssl.getSocketFactory();
                builder.sslSocketFactory(factory, manager);
                builder.hostnameVerifier((hostname, session) -> true);
            } catch (Exception ignored) {
                // 构建失败时回落到系统默认校验。
            }
        }
        return builder.build();
    }

    private static String sha256(byte[] data) {
        try {
            MessageDigest digest = MessageDigest.getInstance("SHA-256");
            byte[] out = digest.digest(data);
            StringBuilder builder = new StringBuilder();
            for (int i = 0; i < out.length; i++) {
                if (i > 0) {
                    builder.append(':');
                }
                builder.append(String.format("%02X", out[i]));
            }
            return builder.toString();
        } catch (Exception e) {
            return "";
        }
    }

    private static final class ProgressRequestBody extends RequestBody {
        private final File file;
        private final MediaType type;
        private final ProgressListener listener;

        ProgressRequestBody(File file, MediaType type, ProgressListener listener) {
            this.file = file;
            this.type = type;
            this.listener = listener;
        }

        @Override
        public MediaType contentType() {
            return type;
        }

        @Override
        public long contentLength() {
            return file.length();
        }

        @Override
        public void writeTo(@NonNull BufferedSink sink) throws IOException {
            long total = Math.max(file.length(), 1);
            long uploaded = 0;
            int lastPercent = -10;
            try (Source source = Okio.source(file)) {
                okio.Buffer buffer = new okio.Buffer();
                long read;
                while ((read = source.read(buffer, 16 * 1024)) != -1) {
                    sink.write(buffer, read);
                    uploaded += read;
                    if (listener != null) {
                        int percent = (int) (uploaded * 100 / total);
                        if (percent - lastPercent >= 3) {
                            lastPercent = percent;
                            listener.onProgress(Math.min(percent, 100));
                        }
                    }
                }
            }
            if (listener != null) {
                listener.onProgress(100);
            }
        }
    }

    /** 只读取文件指定区间的一段，用于分片上传。 */
    private static final class RangeRequestBody extends RequestBody {
        private final File file;
        private final long offset;
        private final long length;
        private final ProgressListener listener;

        RangeRequestBody(File file, long offset, long length,
                         ProgressListener listener) {
            this.file = file;
            this.offset = offset;
            this.length = length;
            this.listener = listener;
        }

        @Override
        public MediaType contentType() {
            return MediaType.parse("application/octet-stream");
        }

        @Override
        public long contentLength() {
            return length;
        }

        @Override
        public void writeTo(@NonNull BufferedSink sink) throws IOException {
            try (java.io.RandomAccessFile source =
                         new java.io.RandomAccessFile(file, "r")) {
                source.seek(offset);
                byte[] buffer = new byte[64 * 1024];
                long remaining = length;
                long sent = 0;
                int lastPercent = -10;
                while (remaining > 0) {
                    int want = (int) Math.min(buffer.length, remaining);
                    int read = source.read(buffer, 0, want);
                    if (read <= 0) {
                        throw new IOException("读取录音文件失败");
                    }
                    sink.write(buffer, 0, read);
                    sent += read;
                    remaining -= read;
                    if (listener != null) {
                        int percent = (int) (sent * 100 / Math.max(length, 1));
                        if (percent - lastPercent >= 3) {
                            lastPercent = percent;
                            listener.onProgress(Math.min(percent, 100));
                        }
                    }
                }
            }
            if (listener != null) {
                listener.onProgress(100);
            }
        }
    }
}
