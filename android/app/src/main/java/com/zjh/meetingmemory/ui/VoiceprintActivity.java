package com.zjh.meetingmemory.ui;

import android.Manifest;
import android.content.pm.PackageManager;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.widget.Toast;

import androidx.activity.result.ActivityResultLauncher;
import androidx.activity.result.contract.ActivityResultContracts;
import androidx.annotation.NonNull;
import androidx.appcompat.app.AppCompatActivity;
import androidx.core.content.ContextCompat;

import com.zjh.meetingmemory.R;
import com.zjh.meetingmemory.core.ApiClient;
import com.zjh.meetingmemory.databinding.ActivityVoiceprintBinding;
import com.zjh.meetingmemory.recording.RecordingState;
import com.zjh.meetingmemory.recording.WavRecorder;

import org.json.JSONObject;

import java.io.File;
import java.io.IOException;
import java.util.Locale;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

import okhttp3.Response;

/**
 * 声纹登记：照读服务端下发的文本，直接录音并上传。
 */
public class VoiceprintActivity extends AppCompatActivity {

    private static final int MAX_SECONDS = 40;
    private static final String FALLBACK_PASSAGE =
            "在清晨的阳光下，我们沿着河边慢慢走着，聊起最近的工作和生活。"
                    + "天气不冷不热，远处传来孩子们的笑声，大家的心情都很轻松。"
                    + "声音是每个人独有的名片。无论是会议室里的讨论，还是电话中的问候，"
                    + "熟悉的声音总能让人立刻想起对方。现在，请用平时说话的语速和音量，"
                    + "把这段话自然、完整、清楚地读一遍。";

    private ActivityVoiceprintBinding binding;
    private ActivityResultLauncher<String> micPermission;
    private final Handler handler = new Handler(Looper.getMainLooper());
    private ExecutorService executor;
    private WavRecorder recorder;
    private File recordFile;
    private boolean recording;
    private int maxSeconds = MAX_SECONDS;

    private final Runnable tick = new Runnable() {
        @Override
        public void run() {
            if (!recording || recorder == null) {
                return;
            }
            long ms = recorder.audioMs();
            binding.tvTimer.setText(format(ms));
            if (ms >= maxSeconds * 1000L) {
                stopRecording();
                return;
            }
            handler.postDelayed(this, 100);
        }
    };

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        binding = ActivityVoiceprintBinding.inflate(getLayoutInflater());
        setContentView(binding.getRoot());
        executor = Executors.newSingleThreadExecutor();
        micPermission = registerForActivityResult(
                new ActivityResultContracts.RequestPermission(), granted -> {
                    if (granted) {
                        startRecordingInternal();
                    } else {
                        status("未获得麦克风权限，无法录音", true);
                    }
                });

        binding.btnBack.setOnClickListener(view -> finish());
        binding.btnRecord.setOnClickListener(view -> requestStart());
        binding.btnStop.setOnClickListener(view -> stopRecording());
        binding.btnUpload.setOnClickListener(view -> upload());
        loadPassage();
    }

    private void loadPassage() {
        ApiClient.get(this).get("/api/speakers/passage", new ApiClient.ApiCallback() {
            @Override
            public void onResponse(int code, String body) {
                String text = FALLBACK_PASSAGE;
                int seconds = MAX_SECONDS;
                if (code == 200) {
                    try {
                        JSONObject json = new JSONObject(body);
                        text = json.optString("text", FALLBACK_PASSAGE);
                        seconds = json.optInt("max_seconds", MAX_SECONDS);
                    } catch (Exception ignored) {
                    }
                }
                final String display = text;
                final int limit = seconds;
                runOnUiThread(() -> {
                    binding.tvPassage.setText(display);
                    maxSeconds = Math.max(10, Math.min(limit, 120));
                });
            }

            @Override
            public void onFailure(IOException error) {
                runOnUiThread(() -> binding.tvPassage.setText(FALLBACK_PASSAGE));
            }
        });
    }

    private void requestStart() {
        if (RecordingState.active) {
            Toast.makeText(this, "会议录音正在进行，请先结束录音再登记声纹。",
                    Toast.LENGTH_LONG).show();
            return;
        }
        if (ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO)
                != PackageManager.PERMISSION_GRANTED) {
            micPermission.launch(Manifest.permission.RECORD_AUDIO);
            return;
        }
        startRecordingInternal();
    }

    private void startRecordingInternal() {
        if (recording) {
            return;
        }
        File dir = new File(getCacheDir(), "voiceprint");
        if (!dir.exists() && !dir.mkdirs()) {
            status("无法创建临时录音目录", true);
            return;
        }
        recordFile = new File(dir, "vp-" + System.currentTimeMillis() + ".wav");
        recorder = new WavRecorder(recordFile, new WavRecorder.Listener() {
            @Override
            public void onAmplitude(float level) {
                runOnUiThread(() -> binding.progressLevel.setProgress(
                        (int) (Math.min(Math.max(level, 0f), 1f) * 100)));
            }

            @Override
            public void onError(String message) {
                runOnUiThread(() -> {
                    status(message, true);
                    stopRecording();
                });
            }
        });
        try {
            recorder.start();
        } catch (Exception error) {
            status("无法开始录音：" + error.getMessage(), true);
            recorder = null;
            return;
        }
        recording = true;
        binding.tvTimer.setText("00:00");
        binding.btnRecord.setEnabled(false);
        binding.btnStop.setEnabled(true);
        binding.btnUpload.setEnabled(false);
        status("正在录音，请照着文字自然朗读…", false);
        handler.post(tick);
    }

    private void stopRecording() {
        if (!recording) {
            return;
        }
        recording = false;
        handler.removeCallbacks(tick);
        float seconds = recorder == null ? 0f : recorder.audioMs() / 1000f;
        try {
            if (recorder != null) {
                recorder.stop();
            }
        } catch (Exception ignored) {
        }
        binding.progressLevel.setProgress(0);
        binding.tvTimer.setText(format((long) (seconds * 1000)));
        if (seconds < 1f) {
            deleteRecordFile();
            status("录音太短，请至少朗读 1 秒后重试。", true);
            binding.btnRecord.setEnabled(true);
            binding.btnStop.setEnabled(false);
            binding.btnUpload.setEnabled(false);
            return;
        }
        if (seconds > 120f) {
            deleteRecordFile();
            status("录音超过 120 秒，请缩短后重试。", true);
            binding.btnRecord.setEnabled(true);
            binding.btnStop.setEnabled(false);
            binding.btnUpload.setEnabled(false);
            return;
        }
        status(String.format(Locale.CHINA,
                "已录制 %.1f 秒，填写姓名后点击“上传登记”。", seconds), false);
        binding.btnRecord.setEnabled(true);
        binding.btnStop.setEnabled(false);
        binding.btnUpload.setEnabled(true);
    }

    private void upload() {
        String name = binding.etName.getText() == null ? ""
                : binding.etName.getText().toString().trim();
        if (name.isEmpty()) {
            status("请先填写姓名", true);
            return;
        }
        if (recordFile == null || !recordFile.exists()) {
            status("请先录制一段声音", true);
            return;
        }
        final File file = recordFile;
        binding.btnRecord.setEnabled(false);
        binding.btnStop.setEnabled(false);
        binding.btnUpload.setEnabled(false);
        status("正在提取声纹并上传，请稍候…", false);
        executor.execute(() -> {
            boolean ok = false;
            String message;
            try (Response response = ApiClient.get(this).uploadVoiceprint(file, name)) {
                String body = response.body() == null ? "" : response.body().string();
                if (response.isSuccessful()) {
                    ok = true;
                    message = "登记成功，可以继续录制下一段。";
                } else if (response.code() == 401) {
                    message = "登录已过期，请重新登录";
                } else {
                    message = ApiClient.errorMessage(body,
                            "上传失败（HTTP " + response.code() + "）");
                }
            } catch (IOException error) {
                message = ApiClient.friendlyError(error);
            }
            final boolean success = ok;
            final String text = message;
            runOnUiThread(() -> onUploaded(success, text));
        });
    }

    private void onUploaded(boolean success, String message) {
        status(message, !success);
        if (success) {
            deleteRecordFile();
            binding.tvTimer.setText("00:00");
            binding.etName.setText("");
            binding.btnUpload.setEnabled(false);
            Toast.makeText(this, message, Toast.LENGTH_SHORT).show();
        } else {
            binding.btnUpload.setEnabled(recordFile != null && recordFile.exists());
        }
        binding.btnRecord.setEnabled(true);
        binding.btnStop.setEnabled(false);
    }

    private void deleteRecordFile() {
        if (recordFile != null) {
            //noinspection ResultOfMethodCallIgnored
            recordFile.delete();
            recordFile = null;
        }
    }

    private String format(long ms) {
        long total = Math.max(0, ms) / 1000;
        return String.format(Locale.CHINA, "%02d:%02d", total / 60, total % 60);
    }

    private void status(String text, boolean error) {
        binding.tvStatus.setText(text);
        binding.tvStatus.setTextColor(ContextCompat.getColor(this,
                error ? R.color.red : R.color.text_muted));
    }

    @Override
    protected void onDestroy() {
        handler.removeCallbacksAndMessages(null);
        if (recording && recorder != null) {
            recording = false;
            try {
                recorder.stop();
            } catch (Exception ignored) {
            }
        }
        deleteRecordFile();
        if (executor != null) {
            executor.shutdownNow();
        }
        super.onDestroy();
    }
}
