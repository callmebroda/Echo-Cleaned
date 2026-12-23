package echo.music.iad1tya.playback.audio

import echo.music.iad1tya.playback.mix.Resampler
import java.io.Closeable
import java.nio.FloatBuffer
import java.util.concurrent.locks.ReentrantReadWriteLock
import kotlin.concurrent.read
import kotlin.concurrent.write

/** Beats and first beats of bars found in a stretch of audio, in ms from its start. */
class TrackedBeats(val beatsMs: DoubleArray, val downbeatsMs: DoubleArray)

/** Finds the beats of a stretch of audio. */
interface BeatTracker {
  fun track(pcm: MonoPcm, shouldCancel: () -> Boolean = { false }): TrackedBeats?
}

/**
 * Beat This! (CPJKU, MIT), the small model: a neural network that marks every beat and every first
 * beat of a bar, trained on many genres. Far surer than onset statistics about which pulse is the
 * beat and which the offbeat, and where bars start. Runs on ONNX Runtime from the converted model
 * and its log-mel front end, the same way the reference implementation runs it: 22.05 kHz mono, 50
 * frames a second, windows of 1500 frames, peaks of the logits above 0, downbeats snapped to the
 * nearest beat.
 */
