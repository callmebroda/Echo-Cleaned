package echo.music.iad1tya.playback.audio

import echo.music.iad1tya.playback.mix.Resampler
import java.io.Closeable
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.nio.LongBuffer
import java.util.concurrent.locks.ReentrantReadWriteLock
import kotlin.concurrent.read
import kotlin.concurrent.write

/** Where a stretch of audio has a voice (singing, rap), as ms ranges from its start. */
interface VocalDetector {
  fun vocals(
    pcm: MonoPcm,
    shouldCancel: () -> Boolean = { false },
    stopAfterFirstLongMs: Long = 0L,
    breaths: MutableList<Long>? = null,
  ): List<LongRange>
}

/**
 * Silero VAD (MIT) on ONNX Runtime: a small voice activity model, 32 ms steps at 16 kHz. Made for
 * speech, it finds rap well and singing mostly; what the mix needs is where a song's last line ends
 * and the next one's first line starts, so two voices are never laid over each other.
 */
