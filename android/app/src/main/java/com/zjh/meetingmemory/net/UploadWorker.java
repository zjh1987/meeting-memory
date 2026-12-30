package com.zjh.meetingmemory.net;

import android.content.Context;
import android.net.ConnectivityManager;
import android.net.Network;
import android.net.NetworkCapabilities;

import androidx.annotation.NonNull;
import androidx.work.BackoffPolicy;
import androidx.work.Constraints;
import androidx.work.Data;
import androidx.work.ExistingWorkPolicy;
import androidx.work.NetworkType;
import androidx.work.OneTimeWorkRequest;
import androidx.work.WorkManager;
import androidx.work.Worker;
import androidx.work.WorkerParameters;

import com.zjh.meetingmemory.core.ApiClient;
import com.zjh.meetingmemory.core.AppPrefs;
import com.zjh.meetingmemory.data.LocalRecording;
import com.zjh.meetingmemory.data.LocalStore;
import com.zjh.meetingmemory.util.Notifications;

import org.json.JSONObject;

import java.io.File;
import java.io.IOException;
import java.util.concurrent.TimeUnit;

import okhttp3.Response;

public class UploadWorker extends Worker {

    private static final String KEY_ID = "recording_id";
    private static final int MAX_ATTEMPTS = 6;

    public UploadWorker(@NonNull Context context, @NonNull WorkerParameters params) {
        super(context, params);
    }

    public static void enqueue(Context context, long id, boolean replace) {
        AppPrefs prefs = new AppPrefs(context);
        Constraints constraints = new Constraints.Builder()
                .setRequiredNetworkType(prefs.wifiOnly()
                        ? NetworkType.UNMETERED : NetworkType.CONNECTED)
                .build();
        OneTimeWorkRequest request = new OneTimeWorkRequest.Builder(UploadWorker.class)
                .setInputData(new Data.Builder().putLong(KEY_ID, id).build())
                .setConstraints(constraints)
                .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, 30, TimeUnit.SECONDS)
                .addTag("mm_upload")
                .build();
        WorkManager.getInstance(context).enqueueUniqueWork(
                "mm-upload-" + id,
                replace ? ExistingWorkPolicy.REPLACE : ExistingWorkPolicy.KEEP,
                request);
    }

    /** 重新登录后，把因会话过期而暂停的录音重新排队。 */
    public static void resumeAuthPending(Context context) {
        AppPrefs prefs = new AppPrefs(context);
        LocalStore store = LocalStore.get(context);
        for (LocalRecording item : store.listAll()) {
            boolean auth = LocalRecording.AUTH.equals(item.state);
            boolean ready = LocalRecording.READY.equals(item.state);
            if (auth || (ready && prefs.autoUpload())) {
                if (auth) {
                    store.setState(item.id, LocalRecording.READY, "");
                }
                enqueue(context, item.id, true);
            }
        }
    }

    /** 进程被系统终止后，把停在“上传中”的录音重新排队。 */
    public static void recoverInterrupted(Context context) {
        try {
            AppPrefs prefs = new AppPrefs(context);
            LocalStore store = LocalStore.get(context);
            for (LocalRecording item : store.listAll()) {
                if (LocalRecording.UPLOADING.equals(item.state)) {
                    // 未登录时只恢复成本地待上传，等登录后由 resumeAuthPending 入队。
                    store.setState(item.id, LocalRecording.READY, "");
                    if (prefs.isConfigured()) {
                        enqueue(context, item.id, false);
                    }
                }
            }
        } catch (Exception ignored) {
        }
    }

    @NonNull
    @Override
    public Result doWork() {
        try {
            return doWorkInner();
        } catch (Exception error) {
            // 任何未预期异常都要把状态从“上传中”恢复，避免列表一直卡在 100%。
            long id = getInputData().getLong(KEY_ID, -1);
            if (id > 0) {
                LocalStore.get(getApplicationContext()).setState(id,
                        LocalRecording.READY,
                        "上传中断，将自动重试："
                                + (error.getMessage() == null
                                ? "未知错误" : error.getMessage()));
            }
            return Result.retry();
        }
    }

    @Override
    public void onStopped() {
        // 切换到移动数据、系统回收进程等会停止任务，此时恢复为待上传。
        long id = getInputData().getLong(KEY_ID, -1);
        if (id > 0) {
            LocalStore store = LocalStore.get(getApplicationContext());
            LocalRecording item = store.get(id);
            if (item != null && LocalRecording.UPLOADING.equals(item.state)) {
                store.setState(id, LocalRecording.READY,
                        "上传被中断，稍后自动重试");
            }
        }
        super.onStopped();
    }

    private Result doWorkInner() {
        long id = getInputData().getLong(KEY_ID, -1);
        if (id <= 0) {
            return Result.failure();
        }
        Context context = getApplicationContext();
        LocalStore store = LocalStore.get(context);
        AppPrefs prefs = new AppPrefs(context);
        LocalRecording item = store.get(id);
        if (item == null) {
            return Result.success();
        }
        if (LocalRecording.DONE.equals(item.state)
                || LocalRecording.UPLOADED.equals(item.state)
                || LocalRecording.PROCESSING.equals(item.state)
                || LocalRecording.SKIPPED.equals(item.state)) {
            return Result.success();
        }
        if (!prefs.isConfigured()) {
            store.setState(id, LocalRecording.AUTH, "登录已过期，请重新登录");
            Notifications.loginExpired(context);
            return Result.failure();
        }
        // 移动数据网络下内网地址不可达，有外网地址时直接切到外网，避免整段重传失败。
        if (onCellular(context) && !prefs.fallbackBaseUrl().isEmpty()
                && !prefs.fallbackBaseUrl().equalsIgnoreCase(
                prefs.activeBaseUrl())) {
            prefs.setActiveBaseUrl(prefs.fallbackBaseUrl());
        }
        File file = new File(item.filePath);
        if (!file.isFile() || file.length() <= 44) {
            store.setState(id, LocalRecording.FAILED, "本机录音文件不存在或不完整");
            Notifications.uploadFinished(context, id, item.title, false,
                    "本机录音文件不存在或不完整", "");
            return Result.failure();
        }

        store.setUploading(id);
        Notifications.uploadProgress(context, id, item.title, 0);

        // 大文件走分片上传：Cloudflare 等网关限制单次请求体 100 MB，
        // 整文件上传会卡在 100% 后被网关拒绝。
        if (ApiClient.shouldChunk(file.length())) {
            return uploadChunked(context, store, item, file);
        }

        try (Response response = ApiClient.get(context).uploadSync(
                file, item.title, item.project, item.templateKey,
                recordedAt(item.startedAt), percent -> {
                    updateProgress(id, item.title, percent);
                })) {
            return handleResponse(context, store, item, response);
        } catch (IOException e) {
            return retryOrGiveUp(store, id, item.title,
                    networkMessage(e));
        }
    }

    private Result uploadChunked(Context context, LocalStore store,
                                 LocalRecording item, File file) {
        long size = Math.max(file.length(), 1);
        int total = ApiClient.chunkCount(size);
        String uploadId = java.util.UUID.randomUUID().toString();
        long uploaded = 0;
        for (int index = 0; index < total; index++) {
            long offset = (long) index * ApiClient.CHUNK_SIZE;
            long length = Math.min(ApiClient.CHUNK_SIZE, size - offset);
            long base = uploaded;
            boolean done = false;
            String lastError = "";
            for (int attempt = 0; attempt < 3 && !done; attempt++) {
                try (Response response = ApiClient.get(context).uploadChunkSync(
                        file, offset, length, uploadId, index, total,
                        file.getName(), percent -> {
                            long sent = base + length * percent / 100;
                            updateProgress(item.id, item.title,
                                    (int) (sent * 100 / size));
                        })) {
                    if (response.isSuccessful()) {
                        done = true;
                        break;
                    }
                    int code = response.code();
                    String body = response.body() == null
                            ? "" : response.body().string();
                    if (code == 401) {
                        store.setState(item.id, LocalRecording.AUTH,
                                "登录已过期，请重新登录");
                        Notifications.loginExpired(context);
                        Notifications.uploadFinished(context, item.id,
                                item.title, false,
                                "登录已过期，登录后会自动继续上传", "");
                        return Result.failure();
                    }
                    lastError = ApiClient.errorMessage(body,
                            "分片上传失败（HTTP " + code + "）");
                } catch (IOException e) {
                    lastError = networkMessage(e);
                }
            }
            if (!done) {
                return retryOrGiveUp(store, item.id, item.title,
                        lastError.isEmpty() ? "分片上传失败" : lastError);
            }
            uploaded += length;
            updateProgress(item.id, item.title, (int) (uploaded * 100 / size));
        }
        try (Response response = ApiClient.get(context).completeUploadSync(
                uploadId, total, file.getName(), item.title, item.project,
                item.templateKey, recordedAt(item.startedAt))) {
            return handleResponse(context, store, item, response);
        } catch (IOException e) {
            return retryOrGiveUp(store, item.id, item.title,
                    networkMessage(e));
        }
    }

    private Result handleResponse(Context context, LocalStore store,
                                  LocalRecording item, Response response)
            throws IOException {
        long id = item.id;
        String body = response.body() == null ? "" : response.body().string();
        if (response.isSuccessful()) {
            String uid = "";
            try {
                uid = new JSONObject(body).optString("uid", "");
            } catch (Exception ignored) {
            }
            if (uid.isEmpty()) {
                return retryOrGiveUp(store, id, item.title,
                        "服务器未返回会议编号");
            }
            store.setUploaded(id, uid);
            Notifications.uploadFinished(context, id, item.title, true,
                    "", uid);
            StatusPollWorker.enqueue(context, id, uid);
            return Result.success();
        }

        int code = response.code();
        String message = ApiClient.errorMessage(body,
                "上传失败（HTTP " + code + "）");
        if (code == 401) {
            store.setState(id, LocalRecording.AUTH, "登录已过期，请重新登录");
            Notifications.loginExpired(context);
            Notifications.uploadFinished(context, id, item.title, false,
                    "登录已过期，登录后会自动继续上传", "");
            return Result.failure();
        }
        if (code == 400 || code == 413 || code == 415 || code == 422) {
            store.setState(id, LocalRecording.FAILED, message);
            Notifications.uploadFinished(context, id, item.title, false,
                    message, "");
            return Result.failure();
        }
        return retryOrGiveUp(store, id, item.title, message);
    }

    private Result retryOrGiveUp(LocalStore store, long id, String title,
                                 String message) {
        if (getRunAttemptCount() >= MAX_ATTEMPTS) {
            store.setState(id, LocalRecording.FAILED,
                    "多次上传失败：" + message + "（可手动重试）");
            Notifications.uploadFinished(getApplicationContext(), id, title,
                    false, "多次上传失败，可回到 App 手动重试", "");
            return Result.failure();
        }
        store.setState(id, LocalRecording.READY,
                "上传未完成，将自动重试：" + message);
        return Result.retry();
    }

    /** 网络错误带上当前使用的地址，便于判断是内网/外网线路问题。 */
    private String networkMessage(IOException error) {
        String base = ApiClient.get(getApplicationContext()).baseUrl();
        return ApiClient.friendlyError(error) + "（" + base + "）";
    }

    private boolean onCellular(Context context) {
        try {
            ConnectivityManager manager = (ConnectivityManager)
                    context.getSystemService(Context.CONNECTIVITY_SERVICE);
            if (manager == null) {
                return false;
            }
            Network network = manager.getActiveNetwork();
            NetworkCapabilities caps = manager.getNetworkCapabilities(network);
            return caps != null
                    && caps.hasTransport(NetworkCapabilities.TRANSPORT_CELLULAR)
                    && !caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI);
        } catch (Exception ignored) {
            return false;
        }
    }

    private void updateProgress(long id, String title, int percent) {
        setProgressAsync(new Data.Builder().putInt("progress", percent).build());
        if (percent % 5 == 0) {
            Notifications.uploadProgress(getApplicationContext(), id, title, percent);
        }
    }

    private String recordedAt(long millis) {
        if (millis <= 0) {
            return "";
        }
        return new java.text.SimpleDateFormat("yyyy-MM-dd HH:mm:ss",
                java.util.Locale.CHINA).format(new java.util.Date(millis));
    }
}
