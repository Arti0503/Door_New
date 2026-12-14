using System;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.Globalization;
using System.Net;
using System.Net.Sockets;
using System.Text;
using System.Threading;
using CCEPL_CAD.Models;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;
using UnityEngine;

namespace CCEPL_CAD
{
    public class UDPManager : MonoBehaviour
    {
        [Header("UDP Settings")]
        [SerializeField] private string _remoteIP = "127.0.0.1";
        [SerializeField] private int _listenPort = 5005;
        [SerializeField] private int _remotePort = 5006;
        [SerializeField] private bool _autoUpdateRemoteIPFromSender = true;

        [Header("Step Telemetry Settings (to LabVIEW)")]
        [SerializeField] internal StepSendFormat _stepSendFormat = StepSendFormat.JSON;
        [SerializeField] private bool _sendFaultStartedAck = true;
        [SerializeField] private bool _sendFullParametersTelemetry = false;
        [SerializeField] private bool _enableContinuousTelemetry = false;
        [SerializeField] private float _telemetryStreamInterval = 1.0f;
        [SerializeField] private bool _sendFeedbackOnReceive = false;

        private UdpClient _receiver;
        private UdpClient _sender;
        private Thread _receiveThread;
        private Thread _streamThread;
        private volatile bool _isRunning;

        private readonly ConcurrentQueue<byte[]> _messageQueue = new();
        private readonly object _endpointLock = new();
        private IPEndPoint _remoteEndPoint;
        
        private string _lastReceivedMessage = string.Empty;
        private readonly List<float> _cachedFloatBuffer = new(64);

        [Header("Telemetry State ('Unity INPUTS from DS3D')")]
        private int _activeFaultCode = 0;
        private int _currentStepNumber = 0;
        private int _totalSteps = 0;
        private int _wrongAttempts = 0;
        private int _stepAccomplished = 0;
        private int _faultCompleted = 0;
        private int _faultSubmitStatus = 0;
        private string _mistakeReasonSummary = string.Empty;
        private string _stepsAttemptsSummary = "0";
        private bool _isResetting = false;
        private volatile bool _isFaultTelemetryActive = false;
        private int _postResetBurstRemaining = 0;
        private readonly object _telemetryLock = new();
        private string _cachedTelemetryJson = string.Empty;

        #region Unity Lifecycle

        /// <summary>
        /// Enables background execution to keep network sockets active when the application is unfocused.
        /// </summary>
        private void Awake()
        {
            Application.runInBackground = true;
            RefreshTelemetrySnapshot("idle");
        }

        /// <summary>
        /// Subscribes to the fault submission event to handle outgoing UDP fault transmissions.
        /// </summary>
        private void OnEnable()
        {
            EventManager.SubmitFault += SubmitFault;
            EventManager.OnStepAccomplished += HandleStepAccomplished;
            EventManager.OnMistakeAccomplished += HandleMistakeAccomplished;
            EventManager.OnFaultFinished += HandleFaultFinished;
            EventManager.OnFaultStarted += HandleFaultStarted;
            EventManager.ResetAnimation += HandleReset;
            EventManager.RequestResetFault += HandleReset;
            EventManager.OnFaultReset += HandleReset;
            EventManager.OnFaultOperationModeChanged += HandleFaultOperationModeChanged;
        }

        /// <summary>
        /// Unsubscribes from the fault submission event when the component is disabled.
        /// </summary>
        private void OnDisable()
        {
            EventManager.SubmitFault -= SubmitFault;
            EventManager.OnStepAccomplished -= HandleStepAccomplished;
            EventManager.OnMistakeAccomplished -= HandleMistakeAccomplished;
            EventManager.OnFaultFinished -= HandleFaultFinished;
            EventManager.OnFaultStarted -= HandleFaultStarted;
            EventManager.ResetAnimation -= HandleReset;
            EventManager.RequestResetFault -= HandleReset;
            EventManager.OnFaultReset -= HandleReset;
            EventManager.OnFaultOperationModeChanged -= HandleFaultOperationModeChanged;
        }

        private bool IsAutoFaultOperationEnabled()
        {
            return RefManager.Instance == null ||
                   RefManager.Instance.FaultManager == null ||
                   !RefManager.Instance.FaultManager.allowUITouchFaultControl;
        }

        private void HandleFaultOperationModeChanged(bool useUIMode)
        {
            if (!useUIMode)
            {
                // Clear deduplication caches so Auto Mode UDP commands apply immediately upon switching back.
                _lastReceivedMessage = string.Empty;
                _lastFaultCommandAction = 0;
                _lastFaultCodeTrigger = 0;
                _lastFaultSkipTrigger = 0;
            }
        }

        /// <summary>
        /// Starts the UDP sender and receiver networking threads upon game start.
        /// </summary>
        private void Start()
        {
            StartUDP();
        }

        /// <summary>
        /// Dequeues and decodes pending UDP packets on the Unity main thread each frame.
        /// </summary>
        private void Update()
        {
            ProcessMessages();
        }

        /// <summary>
        /// Cleans up and stops UDP networking sockets and worker threads when the application quits.
        /// </summary>
        private void OnApplicationQuit()
        {
            StopUDP();
        }

        #endregion

        #region UDP Lifecycle

        /// <summary>
        /// Initializes UDP client sockets and starts the asynchronous background thread for listening to incoming packets.
        /// </summary>
        public void StartUDP()
        {
            if (_isRunning) return;

            try
            {
                _remoteEndPoint = new IPEndPoint(IPAddress.Parse(_remoteIP), _remotePort);

                // Receiver Setup
                _receiver = new UdpClient(_listenPort);
                _receiver.Client.ReceiveTimeout = 1000;

                // Sender Setup
                _sender = CreateSenderSocket();

                _isRunning = true;
                _receiveThread = new Thread(ReceiveLoop)
                {
                    IsBackground = true,
                    Name = "UDP_Receive_Thread"
                };
                _receiveThread.Start();

                _streamThread = new Thread(StreamLoop)
                {
                    IsBackground = true,
                    Name = "UDP_Telemetry_Stream_Thread"
                };
                _streamThread.Start();

                Debug.Log($"[UDPManager] Started. Listening: {_listenPort} | Target: {_remoteIP}:{_remotePort}");
            }
            catch (Exception ex)
            {
                Debug.LogError($"[UDPManager] Start Failed: {ex.Message}");
            }
        }

        private UdpClient CreateSenderSocket()
        {
            var client = new UdpClient();
#if UNITY_STANDALONE_WIN || UNITY_EDITOR_WIN
            try
            {
                const int SIO_UDP_CONNRESET = -1744830452; // 0x9800000C
                client.Client.IOControl(SIO_UDP_CONNRESET, new byte[] { 0 }, new byte[] { 0 });
            }
            catch { }
#endif
            return client;
        }

        private void ReinitializeSender()
        {
            lock (_endpointLock)
            {
                try
                {
                    _sender?.Close();
                }
                catch { }

                try
                {
                    _sender = CreateSenderSocket();
                    Debug.Log("[UDPManager] Sender socket re-initialized successfully.");
                }
                catch (Exception ex)
                {
                    Debug.LogWarning($"[UDPManager] Failed to reinitialize sender socket: {ex.Message}");
                }
            }
        }

        /// <summary>
        /// Stops the background receive thread and closes both sender and receiver UDP clients.
        /// </summary>
        public void StopUDP()
        {
            if (!_isRunning) return;

            _isRunning = false;

            try
            {
                _receiver?.Close();
                _sender?.Close();

                if (_receiveThread != null && _receiveThread.IsAlive)
                {
                    _receiveThread.Join(200);
                }

                if (_streamThread != null && _streamThread.IsAlive)
                {
                    _streamThread.Join(200);
                }

                Debug.Log("[UDPManager] Stopped.");
            }
            catch (Exception ex)
            {
                Debug.LogError($"[UDPManager] Stop Error: {ex.Message}");
            }
            finally
            {
                _receiver = null;
                _sender = null;
                _receiveThread = null;
                _streamThread = null;
            }
        }

        #endregion

        #region Network Loop & Dispatch

        /// <summary>
        /// Continuously listens for incoming UDP datagrams on a background thread and queues them for main thread processing.
        /// </summary>
        private void ReceiveLoop()
        {
            IPEndPoint senderEndPoint = new IPEndPoint(IPAddress.Any, 0);

            while (_isRunning)
            {
                try
                {
                    byte[] data = _receiver.Receive(ref senderEndPoint);

                    if (data != null && data.Length > 0)
                    {
                        if (_autoUpdateRemoteIPFromSender && senderEndPoint.Address != null)
                        {
                            var addr = senderEndPoint.Address;
                            if (addr.IsIPv4MappedToIPv6)
                            {
                                addr = addr.MapToIPv4();
                            }

                            if (!addr.Equals(IPAddress.Any) && !addr.Equals(IPAddress.IPv6Any) && !addr.Equals(IPAddress.None))
                            {
                                lock (_endpointLock)
                                {
                                    if (!_remoteEndPoint.Address.Equals(addr))
                                    {
                                        _remoteEndPoint = new IPEndPoint(addr, _remotePort);
                                    }
                                }
                            }
                        }

                        _messageQueue.Enqueue(data);
                    }
                }
                catch (SocketException)
                {
                    // Expected on socket timeout or close/shutdown
                }
                catch (ThreadAbortException)
                {
                    break;
                }
                catch (Exception ex)
                {
                    if (_isRunning)
                    {
                        Debug.LogError($"[UDPManager] Receive Thread Error: {ex.Message}");
                    }
                }
            }
        }

        /// <summary>
        /// Background streaming thread that continuously sends fault telemetry while a fault procedure is active.
        /// Ensures LabVIEW reads consistent state across the full procedure without timeout/empty gaps.
        /// </summary>
        private void StreamLoop()
        {
            while (_isRunning)
            {
                try
                {
                    if (_enableContinuousTelemetry)
                    {
                        string payloadToSend = null;
                        lock (_telemetryLock)
                        {
                            if (_isFaultTelemetryActive)
                            {
                                payloadToSend = _cachedTelemetryJson;
                            }
                            else if (_postResetBurstRemaining > 0)
                            {
                                _postResetBurstRemaining--;
                                payloadToSend = _cachedTelemetryJson;
                            }
                        }

                        if (!string.IsNullOrEmpty(payloadToSend))
                        {
                            SendString(payloadToSend, false);
                        }
                    }
                }
                catch (ThreadAbortException)
                {
                    break;
                }
                catch (Exception ex)
                {
                    if (_isRunning)
                    {
                        Debug.LogWarning($"[UDPManager] Stream loop warning: {ex.Message}");
                    }
                }

                try
                {
                    int sleepMs = Mathf.Clamp((int)(_telemetryStreamInterval * 1000f), 50, 1000);
                    Thread.Sleep(sleepMs);
                }
                catch (ThreadAbortException)
                {
                    break;
                }
            }
        }

        /// <summary>
        /// Dequeues and passes all queued incoming packets to the packet decoder.
        /// </summary>
        private void ProcessMessages()
        {
            while (_messageQueue.TryDequeue(out byte[] data))
            {
                DecodePacket(data);
            }
        }

        #endregion

        #region Send

        /// <summary>
        /// Encodes fault byte array data into a comma-delimited string and transmits it over UDP.
        /// </summary>
        private void SubmitFault(byte[] data)
        {
            if (data == null || data.Length == 0) return;
            _faultSubmitStatus = 1;
            _stepsAttemptsSummary = string.Join(",", data);
            SendTelemetryToDS3D("fault_submitted");
            SendString(_stepsAttemptsSummary);
        }

        /// <summary>
        /// Sends a UTF-8 encoded string message to the configured remote UDP endpoint.
        /// </summary>
        public void SendString(string message) => SendString(message, true);

        private void SendString(string message, bool logMessage)
        {
            if (string.IsNullOrEmpty(message)) return;

            try
            {
                byte[] data = Encoding.UTF8.GetBytes(message);

                lock (_endpointLock)
                {
                    if (_sender != null && _remoteEndPoint != null)
                    {
                        _sender.Send(data, data.Length, _remoteEndPoint);
                    }
                }

                if (logMessage)
                {
                    Debug.Log($"[UDPManager] SENT -> {message}");
                }
            }
            catch (SocketException sex)
            {
                if (sex.ErrorCode != 10054 && sex.ErrorCode != 10040)
                {
                    Debug.LogWarning($"[UDPManager] Socket warning ({sex.ErrorCode}): {sex.Message}");
                }

                if (sex.ErrorCode == 10038 || sex.ErrorCode == 10050 || sex.ErrorCode == 10051)
                {
                    ReinitializeSender();
                }
            }
            catch (Exception ex)
            {
                Debug.LogError($"[UDPManager] Send Failed: {ex.Message}");
            }
        }

        #endregion

        #region Decoding

        /// <summary>
        /// Decodes incoming UDP raw byte packets to string format and routes them to JSON or CSV parsers.
        /// </summary>
        private void DecodePacket(byte[] data)
        {
            if (data == null || data.Length == 0) return;

            try
            {
                string message = Encoding.UTF8.GetString(data).Trim();
                if (string.IsNullOrEmpty(message)) return;

                bool isDuplicate = (message == _lastReceivedMessage);
                _lastReceivedMessage = message;

                if (!isDuplicate)
                {
                    Debug.Log($"[UDPManager] Received -> {message}");

                    if (message[0] == '{' || message[0] == '[')
                    {
                        DecodeJsonPacket(message);
                    }
                    else
                    {
                        DecodeNonJsonPacket(message);
                    }
                }
                else if (_sendFeedbackOnReceive)
                {
                    string snapshot;
                    lock (_telemetryLock)
                    {
                        snapshot = _cachedTelemetryJson;
                    }
                    if (!string.IsNullOrEmpty(snapshot))
                    {
                        SendString(snapshot, false);
                    }
                }
            }
            catch (Exception ex)
            {
                Debug.LogError($"[UDPManager] Decode Error: {ex.Message}");
            }
        }

        private int _lastFaultCommandAction = 0;
        private int _lastFaultCodeTrigger = 0;
        private int _lastFaultSkipTrigger = 0;
		
        /// <summary>
        /// Parses JSON formatted subsystem configuration data, extracts speeds, amplitudes, and booleans, and broadcasts them via events.
        /// </summary>
        private void DecodeJsonPacket(string jsonString)
        {
            try
            {
                EventManager.OnFaultsReceived?.Invoke(jsonString);

                JToken token = JToken.Parse(jsonString);
                GenericParameterGroup targetParameters = null;

                if (token is JArray rootArray)
                {
                    targetParameters = new GenericParameterGroup
                    {
                        Parameters = rootArray.ToObject<List<GenericParameter>>()
                    };
                }
                else if (token is JObject parsedObject)
                {
                    // 1. Check for Command & Fault Triggering (including Hvac.Fault or Door.Fault array)
                    bool hasCommand = TryProcessJsonCommand(parsedObject);

                    // Check if this payload also contains continuous animation / settings data
                    bool hasSystemSettings = parsedObject.ContainsKey("Hvac") ||
                                             parsedObject.ContainsKey("Bogie") ||
                                             parsedObject.ContainsKey("Door") ||
                                             parsedObject.ContainsKey("Speed") ||
                                             parsedObject.ContainsKey("Amplitude") ||
                                             parsedObject.ContainsKey("Boolean") ||
                                             parsedObject.ContainsKey("Parameters");

                    // If it was purely a command/fault packet without any settings, return early
                    if (hasCommand && !hasSystemSettings)
                    {
                        return;
                    }

                    // Check for Root AnimationConfigData structure (case-insensitive)
                    if (parsedObject.TryGetValue("Hvac", StringComparison.OrdinalIgnoreCase, out JToken hvacToken))
                    {
                        if (hvacToken is JArray hvacArr)
                            targetParameters = new GenericParameterGroup { Parameters = hvacArr.ToObject<List<GenericParameter>>() };
                        else
                            targetParameters = hvacToken.ToObject<GenericParameterGroup>();
                    }
                    else if (parsedObject.TryGetValue("Bogie", StringComparison.OrdinalIgnoreCase, out JToken bogieToken))
                    {
                        if (bogieToken is JArray bogieArr)
                            targetParameters = new GenericParameterGroup { Parameters = bogieArr.ToObject<List<GenericParameter>>() };
                        else
                            targetParameters = bogieToken.ToObject<GenericParameterGroup>();
                    }
                    else if (parsedObject.TryGetValue("Door", StringComparison.OrdinalIgnoreCase, out JToken doorToken))
                    {
                        if (doorToken is JArray doorArr)
                            targetParameters = new GenericParameterGroup { Parameters = doorArr.ToObject<List<GenericParameter>>() };
                        else
                            targetParameters = doorToken.ToObject<GenericParameterGroup>();
                    }
                    else if (parsedObject.TryGetValue("Parameters", StringComparison.OrdinalIgnoreCase, out JToken paramsToken))
                    {
                        if (paramsToken is JArray paramsArr)
                            targetParameters = new GenericParameterGroup { Parameters = paramsArr.ToObject<List<GenericParameter>>() };
                        else
                            targetParameters = parsedObject.ToObject<GenericParameterGroup>();
                    }
                    else
                    {
                        // Fallback to direct GenericParameterGroup payload
                        try { targetParameters = parsedObject.ToObject<GenericParameterGroup>(); } catch { }
                    }
                }

                if (targetParameters == null || targetParameters.Parameters == null) return;

                try
                {
                    EventManager.ReceivedGenericParameters?.Invoke(targetParameters);
                }
                catch (Exception uiEx)
                {
                    Debug.LogError($"[UDPManager] Error processing generic parameters in UI: {uiEx.Message}\n{uiEx.StackTrace}");
                }

                bool emittedStateTelemetry = false;
                if (targetParameters.Parameters.Count > 0)
                {
                    GenericParameter FindParam(string identifier)
                    {
                        return targetParameters.Parameters.Find(p =>
                            string.Equals(p.Name, identifier, StringComparison.OrdinalIgnoreCase) ||
                            string.Equals(p.Label, identifier, StringComparison.OrdinalIgnoreCase) ||
                            (p.Unit != null && p.Unit.IndexOf(identifier, StringComparison.OrdinalIgnoreCase) >= 0)
                        );
                    }

                    var faultCodeParam = FindParam("Fault_Code_Trigger");
                    var faultCommandParam = FindParam("Fault_Command_Action") ?? 
                        targetParameters.Parameters.Find(p => string.Equals(p.DataType, "Command", StringComparison.OrdinalIgnoreCase) || 
                                                              string.Equals(p.Unit, "Command", StringComparison.OrdinalIgnoreCase));
                    var faultCauseParam = FindParam("Fault_Cause_Trigger");
                    var faultSkipParam = FindParam("Fault_Skip_Trigger");

                    int faultCode = faultCodeParam != null ? faultCodeParam.AsInt : 0;
                    int faultCommand = faultCommandParam != null ? faultCommandParam.AsInt : 0;
                    int faultCause = faultCauseParam != null ? faultCauseParam.AsInt : 0;
                    int faultSkip = faultSkipParam != null ? faultSkipParam.AsInt : 0;

                    // Command Action: 0 = Idle, 1 = Trigger, 2 = Reset
                    // Also trigger if faultCode > 0 changed even if Command is 0 (matching HVAC)
                    emittedStateTelemetry = ProcessFaultCommandParameters(faultCode, faultCommand, faultCause, faultSkip);
                }

                if (_sendFeedbackOnReceive && !emittedStateTelemetry)
                {
                    string snapshot;
                    lock (_telemetryLock)
                    {
                        snapshot = _cachedTelemetryJson;
                    }
                    if (!string.IsNullOrEmpty(snapshot))
                    {
                        SendString(snapshot, false);
                    }
                    else
                    {
                        SendTelemetryToDS3D("idle");
                    }
                }
                
            }
            catch (Exception ex)
            {
                Debug.LogError($"[UDPManager] JSON Parse Error: {ex.Message}");
            }
        }

        private bool TryProcessJsonCommand(JObject obj)
        {
            // A. Check for nested or direct Fault array: "Hvac.Fault" or top-level "Fault"
            if (TryProcessFaultArray(obj))
            {
                return true;
            }

            // B. Check for explicit "command" field
            if (obj.TryGetValue("command", StringComparison.OrdinalIgnoreCase, out JToken cmdToken))
            {
                string cmd = cmdToken.ToString().ToLowerInvariant();
                if (cmd == "trigger_fault" || cmd == "start_fault" || cmd == "trigger" || cmd == "fault")
                {
                    if (TryExtractFaultCode(obj, out int fCode))
                    {
                        Debug.Log($"[UDPManager] Triggering Fault from JSON command: {fCode}");
                        TryDispatchFaultTrigger(fCode);
                        return true;
                    }
                }
                else if (cmd == "reset" || cmd == "reset_fault" || cmd == "stop")
                {
                    Debug.Log("[UDPManager] Resetting Fault from JSON command");
                    TryDispatchFaultReset();
                    return true;
                }
                else if (cmd == "skip" || cmd == "skip_step" || cmd == "next" || cmd == "next_step")
                {
                    Debug.Log("[UDPManager] Skip Step from JSON command");
                    TryDispatchFaultSkip();
                    return true;
                }
                // else if (cmd == "set_compression_highlights" || cmd == "compression_highlights" || cmd == "set_highlights" || cmd == "toggle_compression_highlights" || cmd == "compression")
                // {
                //     bool state = true;
                //     if (obj.TryGetValue("state", StringComparison.OrdinalIgnoreCase, out JToken stateToken))
                //     {
                //         state = ExtractBooleanFromToken(stateToken);
                //     }
                //     else if (obj.TryGetValue("value", StringComparison.OrdinalIgnoreCase, out JToken valToken))
                //     {
                //         state = ExtractBooleanFromToken(valToken);
                //     }
                //     Debug.Log($"[UDPManager] Compression Highlights Command -> {state}");
                //     EventManager.RequestToggleCompressionHighlights?.Invoke(state);
                //     return true;
                // }
                // else if (cmd == "set_arrows" || cmd == "arrows" || cmd == "set_arrows_active" || cmd == "toggle_arrows")
                // {
                //     bool state = true;
                //     if (obj.TryGetValue("state", StringComparison.OrdinalIgnoreCase, out JToken stateToken))
                //     {
                //         state = ExtractBooleanFromToken(stateToken);
                //     }
                //     else if (obj.TryGetValue("value", StringComparison.OrdinalIgnoreCase, out JToken valToken))
                //     {
                //         state = ExtractBooleanFromToken(valToken);
                //     }
                //     Debug.Log($"[UDPManager] Arrows Command -> {state}");
                //     EventManager.RequestToggleArrows?.Invoke(state);
                //     return true;
                // }
            }

            // C. Check for direct fault code property: { "fault": 101 } or { "fault_code": 101 }
            if (TryExtractFaultCode(obj, out int directFaultCode))
            {
                Debug.Log($"[UDPManager] Triggering Fault from direct JSON property: {directFaultCode}");
                TryDispatchFaultTrigger(directFaultCode);
                return true;
            }

            // // D. Check for direct compression highlights property: { "compression_highlights": true/false }
            // string[] compKeys = { "compression_highlights", "compression_highlight", "compresser_highlight", "compressor_highlight", "compressor_highlights" };
            // foreach (var key in compKeys)
            // {
            //     if (obj.TryGetValue(key, StringComparison.OrdinalIgnoreCase, out JToken cToken))
            //     {
            //         bool state = ExtractBooleanFromToken(cToken);
            //         Debug.Log($"[UDPManager] Direct Compression Highlights Property -> {state}");
            //         EventManager.RequestToggleCompressionHighlights?.Invoke(state);
            //         return true;
            //     }
            // }
            //
            // // E. Check for direct arrows property: { "arrows": true/false }
            // string[] arrowKeys = { "arrows", "arrows_active", "arrow_active", "idle_arrows" };
            // foreach (var key in arrowKeys)
            // {
            //     if (obj.TryGetValue(key, StringComparison.OrdinalIgnoreCase, out JToken aToken))
            //     {
            //         bool state = ExtractBooleanFromToken(aToken);
            //         Debug.Log($"[UDPManager] Direct Arrows Property -> {state}");
            //         EventManager.RequestToggleArrows?.Invoke(state);
            //         return true;
            //     }
            // }

            // F. Check for nested { "Hvac": { ... } } properties
            if (obj.TryGetValue("Hvac", StringComparison.OrdinalIgnoreCase, out JToken hvacToken) && hvacToken is JObject hvacObj)
            {
                if (TryExtractFaultCode(hvacObj, out int nestedCode))
                {
                    Debug.Log($"[UDPManager] Triggering Fault from nested Hvac JSON: {nestedCode}");
                    TryDispatchFaultTrigger(nestedCode);
                    return true;
                }

                // foreach (var key in compKeys)
                // {
                //     if (hvacObj.TryGetValue(key, StringComparison.OrdinalIgnoreCase, out JToken cToken))
                //     {
                //         bool state = ExtractBooleanFromToken(cToken);
                //         Debug.Log($"[UDPManager] Nested Hvac Compression Highlights -> {state}");
                //         EventManager.RequestToggleCompressionHighlights?.Invoke(state);
                //         return true;
                //     }
                // }
                //
                // foreach (var key in arrowKeys)
                // {
                //     if (hvacObj.TryGetValue(key, StringComparison.OrdinalIgnoreCase, out JToken aToken))
                //     {
                //         bool state = ExtractBooleanFromToken(aToken);
                //         Debug.Log($"[UDPManager] Nested Hvac Arrows -> {state}");
                //         EventManager.RequestToggleArrows?.Invoke(state);
                //         return true;
                //     }
                // }
            }

            return false;
        }

        private bool TryProcessFaultArray(JObject obj)
        {
            JArray faultArray = null;

            if (obj.TryGetValue("Fault", StringComparison.OrdinalIgnoreCase, out JToken directFaultToken) && directFaultToken is JArray directArray)
            {
                faultArray = directArray;
            }
            else if (obj.TryGetValue("Door", StringComparison.OrdinalIgnoreCase, out JToken doorToken))
            {
                if (doorToken is JArray doorArr)
                {
                    faultArray = doorArr;
                }
                else if (doorToken is JObject doorObj && doorObj.TryGetValue("Fault", StringComparison.OrdinalIgnoreCase, out JToken doorFaultToken) && doorFaultToken is JArray doorFaultArray)
                {
                    faultArray = doorFaultArray;
                }
            }
            else if (obj.TryGetValue("Hvac", StringComparison.OrdinalIgnoreCase, out JToken hvacToken))
            {
                if (hvacToken is JArray hvacArr)
                {
                    faultArray = hvacArr;
                }
                else if (hvacToken is JObject hvacObj && hvacObj.TryGetValue("Fault", StringComparison.OrdinalIgnoreCase, out JToken hvacFaultToken) && hvacFaultToken is JArray hvacArray)
                {
                    faultArray = hvacArray;
                }
            }

            if (faultArray == null || faultArray.Count == 0) return false;

            int faultCode = 0;
            int faultCause = 0;
            int faultCommand = 0;

            foreach (var item in faultArray)
            {
                if (item is JObject paramObj)
                {
                    string name = paramObj.Value<string>("Name");
                    string label = paramObj.Value<string>("Label");
                    string remark = paramObj.Value<string>("Remark");
                    float val = 0f;

                    if (paramObj.TryGetValue("Value", StringComparison.OrdinalIgnoreCase, out JToken valToken))
                    {
                        if (valToken.Type == JTokenType.Integer || valToken.Type == JTokenType.Float)
                        {
                            val = valToken.Value<float>();
                        }
                        else if (float.TryParse(valToken.ToString(), System.Globalization.NumberStyles.Any, System.Globalization.CultureInfo.InvariantCulture, out float parsed))
                        {
                            val = parsed;
                        }
                    }
                    if (val == 0f && !string.IsNullOrEmpty(remark))
                    {
                        if (float.TryParse(remark, System.Globalization.NumberStyles.Any, System.Globalization.CultureInfo.InvariantCulture, out float rVal))
                        {
                            val = rVal;
                        }
                    }

                    bool Match(string id) => string.Equals(name, id, StringComparison.OrdinalIgnoreCase) || string.Equals(label, id, StringComparison.OrdinalIgnoreCase);

                    if (Match("Fault_Code_Trigger"))
                    {
                        faultCode = Mathf.RoundToInt(val);
                    }
                    else if (Match("Fault_Cause_Trigger"))
                    {
                        faultCause = Mathf.RoundToInt(val);
                    }
                    else if (Match("Fault_Command_Action"))
                    {
                        faultCommand = Mathf.RoundToInt(val);
                    }
                }
            }

            return ProcessFaultCommandParameters(faultCode, faultCommand, faultCause, 0);
        }

        private bool ProcessFaultCommandParameters(int faultCode, int faultCommand, int faultCause, int faultSkip)
        {
            if (!IsAutoFaultOperationEnabled())
            {
                return false;
            }

            bool executed = false;

            // Command Action: 0 = Idle, 1 = Trigger, 2 = Reset
            if (faultCommand == 1 || (faultCode > 0 && _lastFaultCodeTrigger != faultCode && faultCommand != 2))
            {
                if (faultCode > 0 && (_lastFaultCommandAction != 1 || _lastFaultCodeTrigger != faultCode))
                {
                    _lastFaultCommandAction = 1;
                    _lastFaultCodeTrigger = faultCode;
                    Debug.Log($"[UDPManager] LabVIEW Fault Trigger Received -> Fault Code: {faultCode} (Cause: {faultCause})");
                    executed = true;
                    EventManager.RequestTriggerFault?.Invoke(faultCode);
                }
            }
            else if (faultCommand == 2) // Reset Fault
            {
                if (_lastFaultCommandAction != 2)
                {
                    _lastFaultCommandAction = 2;
                    _lastFaultCodeTrigger = 0;
                    Debug.Log("[UDPManager] LabVIEW Fault Reset Received -> Executing Reset");
                    executed = true;
                    EventManager.RequestResetFault?.Invoke();
                    var resetAck = new FaultResetPayload();
                    SendString(JsonConvert.SerializeObject(resetAck, Formatting.None));
                }
            }
            else if (faultCommand == 0) // Idle
            {
                _lastFaultCommandAction = 0;
                if (faultCode == 0)
                {
                    _lastFaultCodeTrigger = 0;
                }
            }

            if (faultSkip == 1 && _lastFaultSkipTrigger != 1)
            {
                Debug.Log("[UDPManager] LabVIEW Fault Skip Step Received -> Executing Skip");
                EventManager.RequestSkipStep?.Invoke();
            }
            _lastFaultSkipTrigger = faultSkip;

            return executed;
        }

        private void TryDispatchFaultTrigger(int faultCode)
        {
            if (!IsAutoFaultOperationEnabled())
            {
                Debug.Log($"[UDPManager] Ignored network fault trigger ({faultCode}) because UI-based fault operation is active.");
                return;
            }
            EventManager.RequestTriggerFault?.Invoke(faultCode);
        }

        private void TryDispatchFaultReset()
        {
            if (!IsAutoFaultOperationEnabled())
            {
                Debug.Log("[UDPManager] Ignored network fault reset because UI-based fault operation is active.");
                return;
            }
            EventManager.RequestResetFault?.Invoke();
            var resetAck = new FaultResetPayload();
            SendString(JsonConvert.SerializeObject(resetAck, Formatting.None));
        }

        private void TryDispatchFaultSkip()
        {
            if (!IsAutoFaultOperationEnabled())
            {
                Debug.Log("[UDPManager] Ignored network skip step because UI-based fault operation is active.");
                return;
            }
            EventManager.RequestSkipStep?.Invoke();
        }

        private static int ExtractCompressorIndex(string name)
        {
            if (string.IsNullOrEmpty(name)) return -1;
            string lower = name.ToLowerInvariant();
            if (lower.Contains("comp"))
            {
                if (lower.Contains("1")) return 1;
                if (lower.Contains("2")) return 2;
                if (lower.Contains("3")) return 3;
                if (lower.Contains("4")) return 4;
            }
            return -1;
        }


        private static bool TryExtractFaultCode(JObject obj, out int faultCode)
        {
            faultCode = -1;
            string[] keys = { "fault_code", "fault", "FaultIndex", "faultIndex", "code", "faultNumber", "fault_id" };
            foreach (var key in keys)
            {
                if (obj.TryGetValue(key, StringComparison.OrdinalIgnoreCase, out JToken token))
                {
                    if (token.Type == JTokenType.Integer || token.Type == JTokenType.Float)
                    {
                        faultCode = token.Value<int>();
                        return true;
                    }
                    if (token.Type == JTokenType.String && int.TryParse(token.Value<string>(), out int parsed))
                    {
                        faultCode = parsed;
                        return true;
                    }
                }
            }
            return false;
        }

        private static bool ExtractBooleanFromToken(JToken token)
        {
            if (token == null) return false;
            if (token.Type == JTokenType.Boolean) return token.Value<bool>();
            if (token.Type == JTokenType.Integer || token.Type == JTokenType.Float) return token.Value<int>() > 0;
            if (bool.TryParse(token.ToString(), out bool b)) return b;
            if (int.TryParse(token.ToString(), out int i)) return i > 0;
            return false;
        }

        private void DecodeNonJsonPacket(string message)
        {
            string trimmed = message.Trim();

            // 1. Raw integer fault code: e.g. "101", "102"
            if (int.TryParse(trimmed, out int rawCode))
            {
                if (rawCode >= 100 && rawCode < 1000)
                {
                    Debug.Log($"[UDPManager] Detected Raw Fault Code -> {rawCode}");
                    TryDispatchFaultTrigger(rawCode);
                    return;
                }
            }

            // 2. Simple text command: "reset", "compression_on", "compression_off", etc.
            string lower = trimmed.ToLowerInvariant();
            if (lower == "reset" || lower == "reset_fault")
            {
                Debug.Log("[UDPManager] Detected Raw Reset Command");
                TryDispatchFaultReset();
                return;
            }
            // if (lower == "compression_on" || lower == "highlights_on" || lower == "compression_1")
            // {
            //     Debug.Log("[UDPManager] Detected Raw Compression Highlights On Command");
            //     EventManager.RequestToggleCompressionHighlights?.Invoke(true);
            //     return;
            // }
            // if (lower == "compression_off" || lower == "highlights_off" || lower == "compression_0")
            // {
            //     Debug.Log("[UDPManager] Detected Raw Compression Highlights Off Command");
            //     EventManager.RequestToggleCompressionHighlights?.Invoke(false);
            //     return;
            // }
            // if (lower == "arrows_on" || lower == "arrows_1")
            // {
            //     Debug.Log("[UDPManager] Detected Raw Arrows On Command");
            //     EventManager.RequestToggleArrows?.Invoke(true);
            //     return;
            // }
            // if (lower == "arrows_off" || lower == "arrows_0")
            // {
            //     Debug.Log("[UDPManager] Detected Raw Arrows Off Command");
            //     EventManager.RequestToggleArrows?.Invoke(false);
            //     return;
            // }
            if (lower == "skip" || lower == "skip_step" || lower == "next")
            {
                Debug.Log("[UDPManager] Detected Raw Skip Command");
                TryDispatchFaultSkip();
                return;
            }

            // 3. Fallback: CSV Sliders Packet
            DecodeCsvPacket(trimmed);
        }

        private void DecodeCsvPacket(string message)
        {
            _cachedFloatBuffer.Clear();
            var tokens = message.Split(',');

            for (var i = 0; i < tokens.Length; i++)
            {
                if (float.TryParse(tokens[i].Trim(), NumberStyles.Float, CultureInfo.InvariantCulture, out float val))
                {
                    _cachedFloatBuffer.Add(val);
                }
            }

            if (_cachedFloatBuffer.Count > 0)
            {
                EventManager.ReceivedUDPData?.Invoke(new List<float>(_cachedFloatBuffer));
                SendString(string.Join(",", _cachedFloatBuffer));
            }
        }

        /// <summary>
        /// Extracts float values from a list of numeric parameter objects and appends them to a buffer.
        /// </summary>
        private static void ExtractNumericValues(List<NumericParameter> parameters, List<float> outputList)
        {
            if (parameters == null) return;
            foreach (var t in parameters)
            {
                outputList.Add(t.Value);
            }
        }

        #endregion
        
        #region Telemetry & Step Progress Handlers

        private string RefreshTelemetrySnapshot(string eventName)
        {
            var list = new List<TelemetryParameterItem>
            {
                new TelemetryParameterItem { Name = "Active_Fault_Code", Label = "Active Fault Scenario Code", Unit = "Code", DataType = "Integer", Value = _activeFaultCode, Remark = "Active fault (0 = idle)" },
                new TelemetryParameterItem { Name = "Current_Step_Number", Label = "Current Step Number", Unit = "Step", DataType = "Integer", Value = _currentStepNumber, Remark = "Current completed step" },
                new TelemetryParameterItem { Name = "Total_Steps", Label = "Total Steps in Procedure", Unit = "Steps", DataType = "Integer", Value = _totalSteps, Remark = "Total steps in fault" },
                new TelemetryParameterItem { Name = "Wrong_Attempts", Label = "Wrong Tool Attempts Counter", Unit = "Count", DataType = "Integer", Value = _wrongAttempts, Remark = "Mistakes counter" },
                new TelemetryParameterItem { Name = "Step_Accomplished_Status", Label = "Step Accomplished Status", Unit = "Status", DataType = "Boolean", Value = _stepAccomplished, Remark = "0: In progress, 1: Done" },
                new TelemetryParameterItem { Name = "Step_Accomplished", Label = "Step Accomplished Status", Unit = "State", DataType = "Boolean", Value = _stepAccomplished, Remark = "Alias" },
                new TelemetryParameterItem { Name = "Fault_Completed_Status", Label = "Fault Procedure Finished Flag", Unit = "Status", DataType = "Boolean", Value = _faultCompleted, Remark = "0: Active, 1: Finished" },
                new TelemetryParameterItem { Name = "Fault_Completed", Label = "Fault Procedure Finished Flag", Unit = "State", DataType = "Boolean", Value = _faultCompleted, Remark = "Alias" }
            };

            for (int code = 101; code <= 116; code++)
            {
                int isActive = (_activeFaultCode == code) ? 1 : 0;
                list.Add(new TelemetryParameterItem
                {
                    Name = $"Fault_{code}_Status",
                    Label = $"Fault {code} Status",
                    Unit = "D/S",
                    DataType = "Boolean",
                    Value = isActive,
                    Remark = isActive == 1 ? "Active" : "Inactive"
                });
            }

            if (_activeFaultCode > 116)
            {
                list.Add(new TelemetryParameterItem
                {
                    Name = $"Fault_{_activeFaultCode}_Status",
                    Label = $"Fault {_activeFaultCode} Status",
                    Unit = "D/S",
                    DataType = "Boolean",
                    Value = 1,
                    Remark = "Active"
                });
            }

            list.Add(new TelemetryParameterItem { Name = "Fault_Submit_Status", Label = "Repaired Fault Submit Status", Unit = "D/S", DataType = "Boolean", Value = _faultSubmitStatus, Remark = "0: In Progress, 1: Submitted" });
            list.Add(new TelemetryParameterItem { Name = "Download_Fault_Status_Online", Label = "Download Fault Status Online", Unit = "D/S", DataType = "Boolean", Value = _faultSubmitStatus, Remark = "0: In Progress, 1: Submitted" });
            list.Add(new TelemetryParameterItem { Name = "Step_Mistake_Reason_Summary", Label = "Step Mistake Summary Payload", Unit = "Telemetry", DataType = "String", Value = string.IsNullOrEmpty(_mistakeReasonSummary) ? "0" : _mistakeReasonSummary, Remark = "Mistake details" });
            list.Add(new TelemetryParameterItem { Name = "Steps_Attempts_Summary", Label = "Steps Attempts Summary Payload", Unit = "Telemetry", DataType = "String", Value = string.IsNullOrEmpty(_stepsAttemptsSummary) ? "0" : _stepsAttemptsSummary, Remark = "Step attempts summary" });
            list.Add(new TelemetryParameterItem { Name = "Telemetry_Send", Label = "Telemetry Send Sync", Unit = "String", DataType = "String", Value = eventName, Remark = "Sync event" });
            list.Add(new TelemetryParameterItem { Name = "Telemetry_Event", Label = "Telemetry Event Name", Unit = "String", DataType = "String", Value = eventName, Remark = "fault_started/mistake_occurred/step_accomplished/fault_completed" });

            var payload = new DS3DTelemetryGroup { Parameters = list };
            string json = JsonConvert.SerializeObject(payload, Formatting.None);
            lock (_telemetryLock)
            {
                _cachedTelemetryJson = json;
            }
            return json;
        }

        private void SendTelemetryToDS3D(string eventName)
        {
            string json = RefreshTelemetrySnapshot(eventName);
            if (_sendFullParametersTelemetry)
            {
                SendString(json);
            }
        }

        private void HandleMistakeAccomplished(int faultCode, int stepNumber, int totalSteps, int totalMistakes, string reason)
        {
            _activeFaultCode = faultCode;
            _totalSteps = totalSteps;
            _wrongAttempts = totalMistakes;
            _stepAccomplished = 0;
            _mistakeReasonSummary = reason ?? string.Empty;
            SendTelemetryToDS3D("mistake_occurred");

            if (_stepSendFormat == StepSendFormat.JSON || _stepSendFormat == StepSendFormat.Both)
            {
                var payload = new MistakeProgressPayload
                {
                    @event = "mistake_occurred",
                    fault_code = faultCode,
                    step_number = stepNumber,
                    total_steps = totalSteps,
                    total_mistakes = totalMistakes,
                    wrong_attempts = totalMistakes,
                    status = "mistake",
                    reason = reason,
                    is_fault_completed = false,
                    compression_highlights = false,
                    arrows_active = false
                };
                string json = JsonConvert.SerializeObject(payload, Formatting.None);
                Debug.Log($"[UDPManager] Live mistake sent to LabVIEW: {json}");
                SendString(json);
            }
        }

        private void HandleStepAccomplished(int faultCode, int stepNumber, int totalSteps, bool isFaultCompleted)
        {
            int mistakes = (RefManager.Instance != null && RefManager.Instance.UIManager != null)
                ? RefManager.Instance.UIManager.FaultMistakes
                : _wrongAttempts;

            _activeFaultCode = faultCode;
            _currentStepNumber = stepNumber;
            _totalSteps = totalSteps;
            _wrongAttempts = mistakes;
            _stepAccomplished = 1;
            _faultCompleted = isFaultCompleted ? 1 : 0;
            SendTelemetryToDS3D("step_accomplished");

            if (_stepSendFormat == StepSendFormat.RawNumber || _stepSendFormat == StepSendFormat.Both)
            {
                SendString(stepNumber.ToString());
            }

            if (_stepSendFormat == StepSendFormat.JSON || _stepSendFormat == StepSendFormat.Both)
            {
                var payload = new StepProgressPayload
                {
                    @event = "step_completed",
                    fault_code = faultCode,
                    step_number = stepNumber,
                    total_steps = totalSteps,
                    total_mistakes = mistakes,
                    wrong_attempts = mistakes,
                    status = "success",
                    is_fault_completed = isFaultCompleted,
                    compression_highlights = isFaultCompleted,
                    arrows_active = isFaultCompleted
                };
                string json = JsonConvert.SerializeObject(payload, Formatting.None);
                SendString(json);
            }
        }

        private void HandleFaultFinished(int faultCode, int totalSteps, int totalMistakes)
        {
            _activeFaultCode = faultCode;
            _currentStepNumber = totalSteps;
            _totalSteps = totalSteps;
            _wrongAttempts = totalMistakes;
            _stepAccomplished = 1;
            _faultCompleted = 1;
            SendTelemetryToDS3D("fault_completed");

            var payload = new FaultCompletedPayload
            {
                @event = "fault_completed",
                fault_code = faultCode,
                status = "success",
                total_steps = totalSteps,
                total_mistakes = totalMistakes,
                wrong_attempts = totalMistakes,
                is_fault_completed = true,
                compression_highlights = true,
                arrows_active = true
            };
            string json = JsonConvert.SerializeObject(payload, Formatting.None);
            SendString(json);
        }

        private void HandleFaultStarted(int faultCode, int totalSteps)
        {
            _activeFaultCode = faultCode;
            _currentStepNumber = 0;
            _totalSteps = totalSteps;
            _wrongAttempts = 0;
            _stepAccomplished = 0;
            _faultCompleted = 0;
            _faultSubmitStatus = 0;
            _mistakeReasonSummary = string.Empty;
            _stepsAttemptsSummary = "0";

            lock (_telemetryLock)
            {
                _postResetBurstRemaining = 0;
                _isFaultTelemetryActive = true;
            }

            SendTelemetryToDS3D("fault_started");

            if (!_sendFaultStartedAck) return;

            var payload = new FaultStartedPayload
            {
                @event = "fault_started",
                fault_code = faultCode,
                total_steps = totalSteps,
                total_mistakes = 0,
                wrong_attempts = 0,
                status = "started",
                compression_highlights = false,
                arrows_active = false
            };
            string json = JsonConvert.SerializeObject(payload, Formatting.None);
            SendString(json);
        }
        
        private void HandleReset()
        {
            if (_isResetting) return;
            try
            {
                _isResetting = true;
                _lastFaultCommandAction = 0;
                _lastFaultCodeTrigger = 0;
                _lastFaultSkipTrigger = 0;
                _activeFaultCode = 0;
                _currentStepNumber = 0;
                _totalSteps = 0;
                _wrongAttempts = 0;
                _stepAccomplished = 0;
                _faultCompleted = 0;
                _faultSubmitStatus = 0;
                _mistakeReasonSummary = string.Empty;
                _stepsAttemptsSummary = "0";

                lock (_telemetryLock)
                {
                    _isFaultTelemetryActive = false;
                    _postResetBurstRemaining = 5;
                }

                EventManager.OnLogMessage?.Invoke("Fault has been reset", false);
                SendTelemetryToDS3D("fault_reset");
            }
            finally
            {
                _isResetting = false;
            }
        }

        #endregion
    }
}