// Handset replay player: plays one PCM16 mono WAV through AudioTrack from `app_process` as the adb shell user.
// No activity, no window and no audio-focus request, so the owner's screen and audio focus are untouched.
// Usage: CLASSPATH=/data/local/tmp/z0preview.dex app_process / Z0PreviewPlay /data/local/tmp/preview.wav [gain]
// gain (default 0.35) is a per-track level; the phone's own volume setting is never changed.
import android.media.AudioAttributes;
import android.media.AudioDeviceInfo;
import android.media.AudioFormat;
import android.media.AudioTrack;
import android.os.Looper;
import java.io.RandomAccessFile;

public class Z0PreviewPlay {
    static int le32(byte[] b, int o) { return (b[o] & 255) | (b[o + 1] & 255) << 8 | (b[o + 2] & 255) << 16 | (b[o + 3] & 255) << 24; }
    static int le16(byte[] b, int o) { return (b[o] & 255) | (b[o + 1] & 255) << 8; }

    public static void main(String[] args) throws Exception {
        Looper.prepare();
        RandomAccessFile f = new RandomAccessFile(args[0], "r");
        byte[] all = new byte[(int) f.length()];
        f.readFully(all);
        f.close();
        int rate = 0, channels = 0, bits = 0, dataOff = -1, dataLen = 0;
        for (int o = 12; o + 8 <= all.length; ) {
            String id = new String(all, o, 4, "US-ASCII");
            int len = le32(all, o + 4);
            if (id.equals("fmt ")) { channels = le16(all, o + 10); rate = le32(all, o + 12); bits = le16(all, o + 22); }
            if (id.equals("data")) { dataOff = o + 8; dataLen = Math.min(len, all.length - dataOff); break; }
            o += 8 + len + (len & 1);
        }
        if (dataOff < 0 || channels != 1 || bits != 16) throw new IllegalArgumentException("need PCM16 mono WAV");
        int frames = dataLen / 2;
        AudioAttributes attrs = new AudioAttributes.Builder().setUsage(AudioAttributes.USAGE_MEDIA)
                .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH).build();
        AudioFormat fmt = new AudioFormat.Builder().setSampleRate(rate).setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                .setChannelMask(AudioFormat.CHANNEL_OUT_MONO).build();
        int min = AudioTrack.getMinBufferSize(rate, AudioFormat.CHANNEL_OUT_MONO, AudioFormat.ENCODING_PCM_16BIT);
        AudioTrack t = new AudioTrack.Builder().setAudioAttributes(attrs).setAudioFormat(fmt)
                .setTransferMode(AudioTrack.MODE_STREAM).setBufferSizeInBytes(Math.max(min, rate / 5 * 2)).build();
        float gain = args.length > 1 ? Float.parseFloat(args[1]) : 0.35f;
        t.setVolume(gain);
        long started = System.nanoTime();
        t.play();
        int written = 0;
        while (written < dataLen) {
            int n = t.write(all, dataOff + written, Math.min(4096, dataLen - written));
            if (n < 0) throw new IllegalStateException("write " + n);
            written += n;
        }
        AudioDeviceInfo routed = t.getRoutedDevice();
        long deadline = System.nanoTime() + (long) (frames * 1e9 / rate) + 3_000_000_000L;
        while (t.getPlaybackHeadPosition() < frames && System.nanoTime() < deadline) Thread.sleep(20);
        int head = t.getPlaybackHeadPosition();
        double elapsed = (System.nanoTime() - started) / 1e9;
        t.stop();
        t.release();
        System.out.println("{\"rate\":" + rate + ",\"frames\":" + frames + ",\"played_frames\":" + head
                + ",\"seconds\":" + String.format("%.2f", frames / (double) rate) + ",\"elapsed_s\":" + String.format("%.2f", elapsed)
                + ",\"gain\":" + gain + ",\"routed_type\":" + (routed == null ? -1 : routed.getType())
                + ",\"routed_name\":\"" + (routed == null ? "" : String.valueOf(routed.getProductName()).replace("\"", "")) + "\"}");
        System.exit(head >= frames ? 0 : 3);
    }
}
