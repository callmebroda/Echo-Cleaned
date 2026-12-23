package echo.music.iad1tya.listentogether

import echo.music.iad1tya.playback.PlayerConnection
import javax.inject.Inject
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow

/**
 * echolite: Listen Together is disabled in this build.
 *
 * The socket client, the server list, the chat protocol and the room state machine are gone. What
 * is left is the shape the rest of the app compiles against, wired to constants: nothing connects,
 * nothing is stored, nothing schedules work. Every call site behaves as "not in a room".
 */
enum class RoomRole {
  HOST,
  GUEST,
  NONE,
}

data class RoomState(val roomId: String = "", val hostName: String = "")

data class TrackInfo(
  val id: String,
  val title: String,
  val artist: String,
  val album: String? = null,
  val duration: Long,
  val thumbnail: String? = null,
  val suggestedBy: String? = null,
)

class ListenTogetherManager
@Inject
constructor() {
  val roomState: StateFlow<RoomState?> = MutableStateFlow(null)
  val role: StateFlow<RoomRole> = MutableStateFlow(RoomRole.NONE)
  val guestPlaybackRestricted: StateFlow<Boolean> = MutableStateFlow(false)
  val isGuestPlaybackRestricted: Boolean
    get() = false

  fun setPlayerConnection(connection: PlayerConnection?) {}

  fun initialize() {}

  fun joinRoom(code: String, username: String) {}

  fun suggestTrack(track: TrackInfo) {}
}
