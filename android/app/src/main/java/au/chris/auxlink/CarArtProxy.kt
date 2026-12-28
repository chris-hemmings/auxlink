package au.chris.auxlink

import android.content.Context
import android.graphics.Bitmap
import android.media.AudioAttributes
import android.media.AudioFormat
import android.media.AudioTrack
import android.media.MediaMetadata
import android.media.session.MediaController
import android.media.session.MediaSession
import android.media.session.PlaybackState
import android.os.Handler
import android.os.Looper
import android.util.Log

/**
 * Album art when this device is connected straight to the car over Bluetooth
 * (no Pi). Android's Bluetooth stack drops the art for players that publish a
 * queue without album names (Spotify does), so this republishes the current
 * track from our own session with no queue, and passes the car's buttons back
 * to the real player.
 *
 * The car follows whichever session holds the media button, and Android gives
 * that to the app that most recently started playing audio - hence the silent
 * track. It never asks for audio focus, so the real player isn't paused.
 *
 * Main thread only.
 */
class CarArtProxy(private val context: Context) {
    private var session: MediaSession? = null
    private var silence: AudioTrack? = null
    private var source: MediaController? = null
    private var metaKey = ""
    private var stateKey = ""
    private var wasPlaying = false
    private var lastTitle = ""
    private val main = Handler(Looper.getMainLooper())

    /** Restart the silent track, so we are the newest player again. */
    private val claim = Runnable {
        try {
            silence?.let { it.pause(); it.play() }
        } catch (e: IllegalStateException) {
            Log.w(TAG, "claim: ${e.message}")
        }
    }

    private val buttons = object : MediaSession.Callback() {
        override fun onPlay() { source?.transportControls?.play() }
        override fun onPause() { source?.transportControls?.pause() }
        override fun onStop() { source?.transportControls?.stop() }
        override fun onSkipToNext() { source?.transportControls?.skipToNext() }
        override fun onSkipToPrevious() { source?.transportControls?.skipToPrevious() }
        override fun onSeekTo(pos: Long) { source?.transportControls?.seekTo(pos) }
        override fun onFastForward() { source?.transportControls?.fastForward() }
        override fun onRewind() { source?.transportControls?.rewind() }
    }

    fun update(c: MediaController?) {
        val md = c?.metadata
        val title = md?.getString(MediaMetadata.METADATA_KEY_TITLE).orEmpty()
        if (c == null || md == null || title.isEmpty()) return
        source = c
        val s = session ?: open()

        val art = md.getBitmap(MediaMetadata.METADATA_KEY_ALBUM_ART)
            ?: md.getBitmap(MediaMetadata.METADATA_KEY_ART)
            ?: md.getBitmap(MediaMetadata.METADATA_KEY_DISPLAY_ICON)
        val artist = md.getString(MediaMetadata.METADATA_KEY_ARTIST)
            ?: md.getString(MediaMetadata.METADATA_KEY_ALBUM_ARTIST) ?: ""
        val album = md.getString(MediaMetadata.METADATA_KEY_ALBUM).orEmpty()
        val duration = md.getLong(MediaMetadata.METADATA_KEY_DURATION)
        val newMeta = "$title|$artist|$album|$duration|${art?.generationId}"
        if (newMeta != metaKey) {
            metaKey = newMeta
            val b = MediaMetadata.Builder()
                .putString(MediaMetadata.METADATA_KEY_TITLE, title)
                .putString(MediaMetadata.METADATA_KEY_ARTIST, artist)
                .putString(MediaMetadata.METADATA_KEY_ALBUM, album)
                .putLong(MediaMetadata.METADATA_KEY_DURATION, duration)
            if (art != null) b.putBitmap(MediaMetadata.METADATA_KEY_ALBUM_ART, shrink(art))
            s.setMetadata(b.build())
        }

        val ps = c.playbackState
        val playing = ps?.state == PlaybackState.STATE_PLAYING
        val newState = "${ps?.state}|${ps?.position}|${ps?.lastPositionUpdateTime}|${ps?.playbackSpeed}"
        if (ps != null && newState != stateKey) {
            stateKey = newState
            s.setPlaybackState(PlaybackState.Builder()
                .setActions(ACTIONS)
                .setState(ps.state, ps.position, ps.playbackSpeed, ps.lastPositionUpdateTime)
                .build())
        }

        if (playing && (!wasPlaying || title != lastTitle)) {
            // After the real player has started its own audio.
            main.removeCallbacks(claim)
            main.postDelayed(claim, 700)
        } else if (!playing && wasPlaying) {
            main.removeCallbacks(claim)
            silence?.pause()
        }
        wasPlaying = playing
        lastTitle = title
    }

    fun release() {
        main.removeCallbacks(claim)
        silence?.release()
        silence = null
        session?.release()
        session = null
        source = null
        metaKey = ""
        stateKey = ""
        wasPlaying = false
        lastTitle = ""
    }

    private fun open(): MediaSession {
        val s = MediaSession(context, "Phone Link car art")
        s.setCallback(buttons, main)
        s.isActive = true
        session = s
        silence = silentTrack()
        return s
    }

    /** One second of silence, looped. */
    private fun silentTrack(): AudioTrack? = try {
        val rate = 44100
        val data = ShortArray(rate)
        AudioTrack.Builder()
            .setAudioAttributes(AudioAttributes.Builder()
                .setUsage(AudioAttributes.USAGE_MEDIA)
                .setContentType(AudioAttributes.CONTENT_TYPE_MUSIC).build())
            .setAudioFormat(AudioFormat.Builder()
                .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                .setSampleRate(rate)
                .setChannelMask(AudioFormat.CHANNEL_OUT_MONO).build())
            .setTransferMode(AudioTrack.MODE_STATIC)
            .setBufferSizeInBytes(data.size * 2)
            .build().apply {
                write(data, 0, data.size)
                setLoopPoints(0, data.size, -1)
            }
    } catch (e: Exception) {
        Log.w(TAG, "silent track: ${e.message}")
        null
    }

    /** Keep the bitmap small enough to pass between processes. */
    private fun shrink(b: Bitmap): Bitmap =
        if (maxOf(b.width, b.height) <= 400) b
        else Bitmap.createScaledBitmap(b, 400, 400 * b.height / b.width, true)

    companion object {
        private const val TAG = "CarArtProxy"
        const val PREF = "direct_car"
        private const val ACTIONS = PlaybackState.ACTION_PLAY or PlaybackState.ACTION_PAUSE or
            PlaybackState.ACTION_PLAY_PAUSE or PlaybackState.ACTION_STOP or
            PlaybackState.ACTION_SKIP_TO_NEXT or PlaybackState.ACTION_SKIP_TO_PREVIOUS or
            PlaybackState.ACTION_SEEK_TO or PlaybackState.ACTION_FAST_FORWARD or
            PlaybackState.ACTION_REWIND
    }
}
