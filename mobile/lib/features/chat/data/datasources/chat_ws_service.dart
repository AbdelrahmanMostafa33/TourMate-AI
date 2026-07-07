import 'dart:async';
import 'dart:convert';
import 'dart:io' show WebSocket;
import 'package:flutter/foundation.dart';
import 'package:stream_channel/stream_channel.dart';
import 'package:web_socket_channel/io.dart';
import '../../../../core/network/api_config.dart';
import '../../../auth/data/datasources/firebase_auth_service.dart';

/// Connection state for the WebSocket.
enum WsConnectionState {
  disconnected,
  connecting,
  connected,
  reconnecting,
  failed,
}

/// Tracks the last connection parameters so we can reconnect with the same
/// mode after an unexpected disconnect.
class _ConnectionParams {
  final bool isNewChat;
  final String? tripId;
  final String? autoMsg;

  const _ConnectionParams({
    required this.isNewChat,
    this.tripId,
    this.autoMsg,
  });
}

class ChatWebSocketService {
  StreamChannel<dynamic>? _channel;
  StreamSubscription<dynamic>? _wsSubscription;
  Timer? _reconnectTimer;

  final FirebaseAuthService _authService;

  /// Current connection state.
  WsConnectionState _state = WsConnectionState.disconnected;
  WsConnectionState get state => _state;

  /// Stream of connection state changes.
  final _stateController = StreamController<WsConnectionState>.broadcast();
  Stream<WsConnectionState> get stateStream => _stateController.stream;

  /// Broadcast relay for incoming WebSocket messages.
  ///
  /// The raw channel stream is single-subscription, so we relay events
  /// through this broadcast controller so that both the internal
  /// `_wsSubscription` (for error/completion detection) AND the cubit's
  /// listener can coexist without a "Stream has already been listened to"
  /// error.
  ///
  /// Replaced on connection loss so that events buffered in the old
  /// controller are discarded and never relayed to the cubit.
  StreamController<dynamic> _messageController =
      StreamController<dynamic>.broadcast();

  /// Monotonically increasing counter that increments each time an automatic
  /// reconnection is initiated.  The cubit uses this to detect that a new
  /// WebSocket connection has been established and to reset its
  /// assembler/message state so segments from a dropped turn don't mix with
  /// the new turn.
  int _reconnectToken = 0;
  int get reconnectToken => _reconnectToken;

  /// Stream that emits the new [reconnectToken] each time a reconnection is
  /// initiated.  Broadcast so multiple listeners (e.g. the cubit) can subscribe.
  final _reconnectTokenController = StreamController<int>.broadcast();
  Stream<int> get reconnectTokenStream => _reconnectTokenController.stream;

  /// Current reconnect attempt (resets on successful connect or manual disconnect).
  int _reconnectAttempt = 0;
  int _connectionEpoch = 0;
  final int _maxReconnectAttempts;
  final Duration _initialBackoff;
  final Duration _maxBackoff;

  /// Whether the user explicitly called [disconnect]. When true, we will NOT
  /// auto-reconnect -- the user intentionally left the chat.
  bool _userDisconnected = false;

  /// Last connection parameters, used for automatic reconnection.
  _ConnectionParams? _lastParams;
  final List<Map<String, dynamic>> _pendingTurns = [];
  String? _activeTurnId;
  String? _aiSessionId;
  int _turnIdCounter = 0;

  /// Optional factory for creating WebSocket channels (injectable for testing).
  final StreamChannel<dynamic> Function(String url)? _channelFactory;

  // The WebSocket implementation sends protocol-level ping frames. The
  // server can answer these while its application handler is busy generating
  // an AI response, unlike JSON heartbeat messages handled by receive_json().
  static const Duration _pingInterval = Duration(seconds: 30);

  // Keep the constructor's public parameter names separate from private state.
  ChatWebSocketService(
    this._authService, {
    StreamChannel<dynamic> Function(String url)? channelFactory,
    int maxReconnectAttempts = 6,
    Duration initialBackoff = const Duration(seconds: 1),
    Duration maxBackoff = const Duration(seconds: 30),
  })  :
        // ignore: prefer_initializing_formals
        _channelFactory = channelFactory,
        // ignore: prefer_initializing_formals
        _maxReconnectAttempts = maxReconnectAttempts,
        // ignore: prefer_initializing_formals
        _initialBackoff = initialBackoff,
        // ignore: prefer_initializing_formals
        _maxBackoff = maxBackoff;

  /// Stream of incoming WebSocket messages.
  ///
  /// This is a broadcast stream relayed from the raw channel, so
  /// multiple listeners are safe.
  Stream<dynamic> get stream => _messageController.stream;

  // -- Public API ---------------------------------------------------------

  /// Connect to a new (fresh) chat session.
  Future<void> connectNewChat() async {
    _userDisconnected = false;
    _reconnectAttempt = 0;
    _aiSessionId = null;
    _lastParams = const _ConnectionParams(isNewChat: true);
    await _connect();
  }

  /// Connect to an existing trip's chat session.
  Future<void> connectToTrip(String tripId, {String? autoMsg}) async {
    _userDisconnected = false;
    _reconnectAttempt = 0;
    _lastParams = _ConnectionParams(
      isNewChat: false,
      tripId: tripId,
      autoMsg: autoMsg,
    );
    await _connect();
  }

  void sendMessage(String message, {Uint8List? imageBytes}) {
    final turnId =
        'tm-${DateTime.now().microsecondsSinceEpoch}-${_turnIdCounter++}';
    final payload = <String, dynamic>{"message": message, "turn_id": turnId};
    if (_aiSessionId != null) payload["session_id"] = _aiSessionId;
    if (imageBytes != null) {
      payload["image"] = base64Encode(imageBytes);
    }
    debugPrint('[WS] 📤 sendMessage: channel=${_channel != null ? "alive" : "NULL"}, message="${message.length > 80 ? "${message.substring(0, 80)}..." : message}"');
    _pendingTurns.add(payload);
    _flushPendingTurns();
  }

  /// Update the connection parameters to point to an existing trip's chat.
  /// Called after a new chat creates a trip, so that if the WebSocket
  /// reconnects, it connects to the trip's existing conversation instead
  /// of creating another fresh one.
  void updateConnectionToTrip(String tripId) {
    debugPrint('[WS] updateConnectionToTrip: tripId=$tripId');
    _lastParams = _ConnectionParams(
      isNewChat: false,
      tripId: tripId,
    );
  }

  /// Explicitly disconnect. Disables automatic reconnection.
  void disconnect() {
    _userDisconnected = true;
    _connectionEpoch++;
    _cancelReconnect();
    _cleanup();
    _pendingTurns.clear();
    _activeTurnId = null;
    _aiSessionId = null;
    _setState(WsConnectionState.disconnected);
  }

  /// Dispose all resources.
  void dispose() {
    _userDisconnected = true;
    _connectionEpoch++;
    _cancelReconnect();
    _cleanup();
    if (!_stateController.isClosed) {
      _stateController.add(WsConnectionState.disconnected);
      _stateController.close();
    }
    if (!_messageController.isClosed) {
      _messageController.close();
    }
    if (!_reconnectTokenController.isClosed) {
      _reconnectTokenController.close();
    }
    _state = WsConnectionState.disconnected;
  }

  // -- Internal -----------------------------------------------------------

  Future<void> _connect() async {
    if (_state == WsConnectionState.connecting ||
        _state == WsConnectionState.connected) {
      debugPrint('[WS] _connect: already $_state, skipping');
      return;
    }

    final connectionEpoch = ++_connectionEpoch;
    _setState(WsConnectionState.connecting);

    try {
      final token = await _authService.getToken();
      if (_userDisconnected || connectionEpoch != _connectionEpoch) return;
      final url = _buildUrl(token);
      debugPrint('[WS] _connect: url=${url.split('?').first}… (token=${token != null ? 'present' : 'null'})');

      if (_channelFactory != null) {
        _channel = _channelFactory(url);
      } else {
        // Use WebSocket.connect() directly (not IOWebSocketChannel.connect())
        // so connection errors (e.g. 403) are caught by this try-catch at the
        // Future level, not by the stream's onError handler alone.  The
        // web_socket_channel package's internal Future<WebSocket> can propagate
        // errors to the zone as unhandled exceptions even when the stream's
        // onError catches them.
        final ws = await WebSocket.connect(url);
        if (_userDisconnected || connectionEpoch != _connectionEpoch) {
          await ws.close();
          return;
        }
        ws.pingInterval = _pingInterval;
        _channel = IOWebSocketChannel(ws) as StreamChannel<dynamic>;
      }
      if (_userDisconnected || connectionEpoch != _connectionEpoch) {
        _channel?.sink.close();
        _channel = null;
        return;
      }

      // Listen for connection close to trigger reconnection and relay data
      // messages through the broadcast controller.
      _wsSubscription?.cancel();
      final relayController = _messageController;
      _wsSubscription = _channel!.stream.listen(
        (data) {
          if (connectionEpoch != _connectionEpoch) return;
          _acknowledgeTurn(data);
          // Relay all messages to the broadcast controller for the cubit.
          if (!relayController.isClosed) {
            relayController.add(data);
          }
        },
        onError: (e) {
          if (connectionEpoch != _connectionEpoch) return;
          debugPrint('[WS] _connect: stream onError: $e');
          _onConnectionLost();
        },
        onDone: () {
          if (connectionEpoch != _connectionEpoch) return;
          debugPrint('[WS] _connect: stream onDone (connection closed)');
          _onConnectionLost();
        },
      );

      _reconnectAttempt = 0;
      _setState(WsConnectionState.connected);
      _flushPendingTurns();
      debugPrint('[WS] _connect: connected OK');
    } catch (e) {
      if (_userDisconnected || connectionEpoch != _connectionEpoch) return;
      debugPrint('[WS] _connect: exception: $e');
      _onConnectionLost();
    }
  }

  String _buildUrl(String? token) {
    final params = _lastParams!;
    final tokenParam = token?.trim() ?? '';

    if (params.isNewChat) {
      return "${ApiConfig.wsBaseUrl}/api/v1/ws/chat/new?token=$tokenParam";
    } else {
      final autoMsgParam = params.autoMsg != null
          ? "&auto_msg=${Uri.encodeComponent(params.autoMsg!)}"
          : '';
      return "${ApiConfig.wsBaseUrl}/api/v1/ws/chat/${params.tripId}?token=$tokenParam$autoMsgParam";
    }
  }

  void _onConnectionLost() {
    // If the user explicitly disconnected, don't auto-reconnect.
    if (_userDisconnected) return;

    // Invalidate callbacks from this channel before closing it. A channel can
    // report both an error and completion for one failure; only the first
    // callback should schedule a reconnect.
    _connectionEpoch++;
    _activeTurnId = null;

    // Drop any events still buffered in the message relay so they are not
    // delivered to the cubit on the now-stale old connection.
    _resetMessageRelay();

    // Signal that a new connection attempt is starting so the cubit can
    // reset its assembler/message state before the new turn begins.
    _reconnectToken++;
    if (!_reconnectTokenController.isClosed) {
      _reconnectTokenController.add(_reconnectToken);
    }

    _cleanup();
    _scheduleReconnect();
  }

  /// Drop the current message relay controller and replace it with a fresh
  /// one.  Any events buffered in the old controller are discarded, so they
  /// cannot be relayed to the cubit after the connection has been lost.
  void _resetMessageRelay() {
    if (!_messageController.isClosed) {
      _messageController.close();
    }
    _messageController = StreamController<dynamic>.broadcast();
  }

  void _scheduleReconnect() {
    if (_reconnectAttempt >= _maxReconnectAttempts) {
      _setState(WsConnectionState.failed);
      return;
    }

    _setState(WsConnectionState.reconnecting);

    // Exponential backoff: 1s, 2s, 4s, 8s, 16s, 30s (capped).
    final delayMs = _initialBackoff.inMilliseconds * (1 << _reconnectAttempt);
    final clampedMs = delayMs > _maxBackoff.inMilliseconds
        ? _maxBackoff.inMilliseconds
        : delayMs;
    final delay = Duration(milliseconds: clampedMs);

    _reconnectAttempt++;
    _reconnectTimer = Timer(delay, () async {
      if (_userDisconnected) return;
      await _connect();
    });
  }

  void _cancelReconnect() {
    _reconnectTimer?.cancel();
    _reconnectTimer = null;
  }

  void _cleanup() {
    _wsSubscription?.cancel();
    _wsSubscription = null;
    _channel?.sink.close();
    _channel = null;
  }

  void _flushPendingTurns() {
    if (_channel == null || _state != WsConnectionState.connected) return;
    if (_activeTurnId != null || _pendingTurns.isEmpty) return;

    final payload = _pendingTurns.first;
    _activeTurnId = payload['turn_id'] as String?;
    try {
      _channel!.sink.add(jsonEncode(payload));
      debugPrint('[WS] sent turn=$_activeTurnId');
    } catch (e) {
      _activeTurnId = null;
      debugPrint('[WS] send failed, queued turn will retry: $e');
      _onConnectionLost();
    }
  }

  void _acknowledgeTurn(dynamic raw) {
    Map<String, dynamic>? event;
    try {
      if (raw is Map<String, dynamic>) {
        event = raw;
      } else if (raw is String) {
        final decoded = jsonDecode(raw);
        if (decoded is Map<String, dynamic>) event = decoded;
      }
    } catch (_) {
      return;
    }
    if (event == null) return;

    final eventType = event['type'];
    if (eventType == 'conversation.session') {
      final data = event['data'];
      if (data is Map<String, dynamic>) {
        final sessionId = data['session_id'] as String?;
        if (sessionId != null && sessionId.isNotEmpty) {
          _aiSessionId = sessionId;
        }
      }
      return;
    }
    if (eventType != 'assistant.response.completed' && eventType != 'done') {
      return;
    }
    final responseId = event['response_id'] as String?;
    if (responseId != null && responseId != _activeTurnId) return;

    if (_pendingTurns.isNotEmpty &&
        _pendingTurns.first['turn_id'] == _activeTurnId) {
      _pendingTurns.removeAt(0);
    }
    _activeTurnId = null;
    _flushPendingTurns();
  }

  void _setState(WsConnectionState newState) {
    if (_state == newState) return;
    _state = newState;
    if (!_stateController.isClosed) {
      _stateController.add(newState);
    }
  }
}
