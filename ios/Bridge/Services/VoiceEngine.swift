import AVFoundation
import MediaPlayer
import Speech

enum VoiceState: Equatable {
    case off        // away mode off, audio idle
    case idle       // away mode on, waiting for updates
    case speaking
    case listening
}

/// Feeds mic buffers to whichever speech request is active. Runs on the audio thread.
final class AudioTap {
    private let lock = NSLock()
    private var request: SFSpeechAudioBufferRecognitionRequest?
    private var lastLevel = Date.distantPast
    var onLevel: ((Float) -> Void)?

    func setRequest(_ r: SFSpeechAudioBufferRecognitionRequest?) {
        lock.lock()
        request = r
        lock.unlock()
    }

    func process(_ buffer: AVAudioPCMBuffer) {
        lock.lock()
        let r = request
        lock.unlock()
        guard let r = r else { return }
        r.append(buffer)
        guard let samples = buffer.floatChannelData?[0], buffer.frameLength > 0 else { return }
        let n = Int(buffer.frameLength)
        var sum: Float = 0
        for i in 0..<n { sum += samples[i] * samples[i] }
        let now = Date()
        if now.timeIntervalSince(lastLevel) > 0.1 {
            lastLevel = now
            onLevel?(sqrt(sum / Float(n)))
        }
    }
}

/// Owns the audio session while away mode is on: speaks updates, listens for replies
/// (on-device speech recognition), plays earcons, and optionally reacts to an AirPods
/// squeeze or a wake phrase. Keeping the mic engine running is what lets the app keep
/// working with the phone locked in your pocket.
final class VoiceEngine: NSObject, ObservableObject, AVSpeechSynthesizerDelegate {
    @Published private(set) var state: VoiceState = .off
    @Published private(set) var partial = ""
    @Published private(set) var level: Float = 0

    /// AirPods squeeze / headset button (only when other audio isn't mixed in).
    var onPushToTalk: (() -> Void)?
    /// Called with what you said after the wake phrase (nil if nothing).
    var onWake: ((String?) -> Void)?
    /// One-line problems worth telling you about.
    var onProblem: ((String) -> Void)?

    var voiceIdentifier = ""
    var rate: Float = 0.52

    private var engine = AVAudioEngine()
    private var earcons = EarconPlayer()
    private var silence = AVAudioPlayerNode()
    private let tap = AudioTap()
    private let synth = AVSpeechSynthesizer()
    private var recognizer: SFSpeechRecognizer?

    private var graphBuilt = false
    private var tapInstalled = false
    private var observers: [NSObjectProtocol] = []
    private var remoteTargets: [(MPRemoteCommand, Any)] = []

    private var mix = true
    private var wakePhrase: String?
    private var contextual: [String] = []

    private var speakCompletion: (() -> Void)?
    private var currentUtterance: AVSpeechUtterance?

    private enum Mode { case none, wake, listen }
    private var mode: Mode = .none
    private var request: SFSpeechAudioBufferRecognitionRequest?
    private var recognitionTask: SFSpeechRecognitionTask?
    private var listenCompletion: ((String?) -> Void)?
    private var listenStart = Date()
    private var lastChange = Date()
    private var bestText = ""
    private var window: TimeInterval = 8
    private var endSilence: TimeInterval = 1.5
    private var tickTimer: Timer?
    private var wakeRestart: DispatchWorkItem?
    private var wakeFailures = 0

    override init() {
        super.init()
        synth.delegate = self
        tap.onLevel = { [weak self] value in
            DispatchQueue.main.async {
                guard let self = self, self.mode == .listen else { return }
                self.level = value
            }
        }
    }

    var isRunning: Bool { state != .off }

    // MARK: - Permissions

    static func requestPermissions(_ done: @escaping (String?) -> Void) {
        AVAudioApplication.requestRecordPermission { granted in
            guard granted else {
                DispatchQueue.main.async { done("Microphone access is off. Turn it on in Settings, Bridge.") }
                return
            }
            SFSpeechRecognizer.requestAuthorization { status in
                DispatchQueue.main.async {
                    done(status == .authorized ? nil : "Speech recognition is off. Turn it on in Settings, Bridge.")
                }
            }
        }
    }

    // MARK: - Start / stop

    func start(mixWithOthers: Bool, wakePhrase: String?, contextual: [String]) throws {
        if isRunning { stop() }
        mix = mixWithOthers
        let phrase = wakePhrase?.lowercased().trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        self.wakePhrase = phrase.isEmpty ? nil : phrase
        self.contextual = contextual
        recognizer = SFSpeechRecognizer(locale: Locale(identifier: "en-US")) ?? SFSpeechRecognizer()
        try configureSession()
        try startEngine()
        addObservers()
        if !mix { setupRemoteCommands() }
        state = .idle
        earcons.play(.chime)
        startWakeIfNeeded()
    }

    func stop() {
        cancelRecognition()
        wakeRestart?.cancel()
        speakCompletion = nil
        currentUtterance = nil
        if synth.isSpeaking { synth.stopSpeaking(at: .immediate) }
        removeRemoteCommands()
        removeObservers()
        if tapInstalled {
            engine.inputNode.removeTap(onBus: 0)
            tapInstalled = false
        }
        silence.stop()
        earcons.node.stop()
        engine.stop()
        try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
        state = .off
        level = 0
    }

    func updateContextualStrings(_ strings: [String]) {
        contextual = strings
    }

    func play(_ tone: EarconPlayer.Tone) {
        guard isRunning else { return }
        earcons.play(tone)
    }

    private func configureSession() throws {
        let session = AVAudioSession.sharedInstance()
        var options: AVAudioSession.CategoryOptions = [.allowBluetooth, .defaultToSpeaker]
        if mix { options.insert(.mixWithOthers) }
        try session.setCategory(.playAndRecord, mode: .default, options: options)
        try session.setActive(true)
    }

    private func startEngine() throws {
        if !graphBuilt {
            earcons.attach(to: engine)
            engine.attach(silence)
            engine.connect(silence, to: engine.mainMixerNode, format: earcons.format)
            graphBuilt = true
        }
        installTap()
        engine.prepare()
        try engine.start()
        if !mix { loopSilence() }
    }

    private func installTap() {
        let input = engine.inputNode
        if tapInstalled {
            input.removeTap(onBus: 0)
            tapInstalled = false
        }
        let format = input.outputFormat(forBus: 0)
        guard format.sampleRate > 0, format.channelCount > 0 else { return }
        let sink = tap
        input.installTap(onBus: 0, bufferSize: 1024, format: format) { buffer, _ in
            sink.process(buffer)
        }
        tapInstalled = true
    }

    /// Silent audio keeps the app the "Now Playing" app so AirPods squeezes reach us.
    private func loopSilence() {
        guard let buffer = AVAudioPCMBuffer(pcmFormat: earcons.format, frameCapacity: 44100) else { return }
        buffer.frameLength = 44100  // zero-filled
        silence.stop()
        silence.scheduleBuffer(buffer, at: nil, options: .loops, completionHandler: nil)
        silence.play()
    }

    // MARK: - System events

    private func addObservers() {
        removeObservers()
        let nc = NotificationCenter.default
        observers.append(nc.addObserver(forName: .AVAudioEngineConfigurationChange, object: engine,
                                        queue: .main) { [weak self] _ in self?.restartAudio(reason: "route change") })
        observers.append(nc.addObserver(forName: AVAudioSession.interruptionNotification, object: nil,
                                        queue: .main) { [weak self] note in self?.handleInterruption(note) })
        observers.append(nc.addObserver(forName: AVAudioSession.mediaServicesWereResetNotification, object: nil,
                                        queue: .main) { [weak self] _ in self?.rebuildAfterReset() })
    }

    private func removeObservers() {
        observers.forEach { NotificationCenter.default.removeObserver($0) }
        observers.removeAll()
    }

    private func restartAudio(reason: String) {
        guard isRunning else { return }
        if mode == .listen {
            finishListening(with: bestText.isEmpty ? nil : bestText, silent: true)
        } else {
            cancelRecognition()
        }
        do {
            try AVAudioSession.sharedInstance().setActive(true)
            installTap()
            engine.prepare()
            if !engine.isRunning { try engine.start() }
            if !mix { loopSilence() }
            startWakeIfNeeded()
        } catch {
            onProblem?("Audio stopped after a \(reason): \(error.localizedDescription)")
        }
    }

    private func handleInterruption(_ note: Notification) {
        guard let raw = note.userInfo?[AVAudioSessionInterruptionTypeKey] as? UInt,
              let type = AVAudioSession.InterruptionType(rawValue: raw) else { return }
        switch type {
        case .began:
            if mode == .listen { finishListening(with: nil, silent: true) } else { cancelRecognition() }
        case .ended:
            restartAudio(reason: "interruption")
        @unknown default:
            break
        }
    }

    private func rebuildAfterReset() {
        guard isRunning else { return }
        cancelRecognition()
        removeObservers()
        engine = AVAudioEngine()
        earcons = EarconPlayer()
        silence = AVAudioPlayerNode()
        graphBuilt = false
        tapInstalled = false
        do {
            try configureSession()
            try startEngine()
            addObservers()
            startWakeIfNeeded()
        } catch {
            onProblem?("Audio system reset and couldn't restart: \(error.localizedDescription)")
        }
    }

    // MARK: - AirPods squeeze

    private func setupRemoteCommands() {
        removeRemoteCommands()
        let center = MPRemoteCommandCenter.shared()
        for command in [center.togglePlayPauseCommand, center.playCommand, center.pauseCommand] {
            command.isEnabled = true
            let target = command.addTarget { [weak self] _ in
                DispatchQueue.main.async { self?.onPushToTalk?() }
                return .success
            }
            remoteTargets.append((command, target))
        }
        MPNowPlayingInfoCenter.default().nowPlayingInfo = [
            MPMediaItemPropertyTitle: "Away mode",
            MPMediaItemPropertyArtist: "Bridge",
            MPNowPlayingInfoPropertyPlaybackRate: 1.0,
            MPNowPlayingInfoPropertyIsLiveStream: true,
        ]
    }

    private func removeRemoteCommands() {
        for (command, target) in remoteTargets { command.removeTarget(target) }
        remoteTargets.removeAll()
        MPNowPlayingInfoCenter.default().nowPlayingInfo = nil
    }

    // MARK: - Speaking

    func speak(_ text: String, completion: @escaping () -> Void) {
        guard isRunning else { completion(); return }
        pauseWake()
        if mode == .listen { finishListening(with: nil, silent: true) }
        speakCompletion = completion
        state = .speaking
        let utterance = AVSpeechUtterance(string: text)
        utterance.voice = resolveVoice()
        utterance.rate = rate
        utterance.postUtteranceDelay = 0.05
        currentUtterance = utterance
        synth.speak(utterance)
    }

    /// Stop talking without running the completion (barge-in).
    func stopSpeaking() {
        speakCompletion = nil
        currentUtterance = nil
        if synth.isSpeaking { synth.stopSpeaking(at: .immediate) }
        if state == .speaking { state = .idle }
    }

    func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didFinish utterance: AVSpeechUtterance) {
        DispatchQueue.main.async { self.utteranceEnded(utterance) }
    }

    func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didCancel utterance: AVSpeechUtterance) {
        DispatchQueue.main.async { self.utteranceEnded(utterance) }
    }

    private func utteranceEnded(_ utterance: AVSpeechUtterance) {
        guard utterance === currentUtterance else { return }
        currentUtterance = nil
        if state == .speaking { state = .idle }
        let completion = speakCompletion
        speakCompletion = nil
        completion?()
        if mode == .none && !synth.isSpeaking && state == .idle { startWakeIfNeeded() }
    }

    private func resolveVoice() -> AVSpeechSynthesisVoice? {
        if !voiceIdentifier.isEmpty, let voice = AVSpeechSynthesisVoice(identifier: voiceIdentifier) {
            return voice
        }
        return VoiceEngine.bestVoice()
    }

    static func availableVoices() -> [AVSpeechSynthesisVoice] {
        AVSpeechSynthesisVoice.speechVoices()
            .filter { $0.language.hasPrefix("en") && !$0.voiceTraits.contains(.isNoveltyVoice) }
            .sorted { lhs, rhs in
                if rank(lhs) != rank(rhs) { return rank(lhs) > rank(rhs) }
                return lhs.name < rhs.name
            }
    }

    static func bestVoice() -> AVSpeechSynthesisVoice? {
        let us = availableVoices().filter { $0.language == "en-US" }
        return us.first ?? AVSpeechSynthesisVoice(language: "en-US")
    }

    static func rank(_ voice: AVSpeechSynthesisVoice) -> Int {
        switch voice.quality {
        case .premium: return 3
        case .enhanced: return 2
        default: return 1
        }
    }

    // MARK: - Listening

    /// Open the mic for a reply. Completion gets your words, or nil if you said nothing.
    func listen(window: TimeInterval, endSilence: TimeInterval, completion: @escaping (String?) -> Void) {
        guard isRunning else { completion(nil); return }
        guard let recognizer = recognizer, recognizer.isAvailable else {
            onProblem?("Speech recognition isn't available right now.")
            completion(nil)
            return
        }
        guard tapInstalled else {
            onProblem?("No microphone input available.")
            completion(nil)
            return
        }
        if synth.isSpeaking { stopSpeaking() }
        wakeRestart?.cancel()
        cancelRecognition()
        self.window = window
        self.endSilence = endSilence
        listenCompletion = completion
        beginRecognition(.listen)
        earcons.play(.listen)
    }

    /// Stop listening now and use what was heard so far.
    func finishListeningNow() {
        finishListening(with: bestText.isEmpty ? nil : bestText)
    }

    /// Drop whatever is being heard.
    func cancelListening() {
        finishListening(with: nil)
    }

    private func beginRecognition(_ newMode: Mode) {
        let req = SFSpeechAudioBufferRecognitionRequest()
        req.shouldReportPartialResults = true
        req.taskHint = newMode == .wake ? .search : .dictation
        req.addsPunctuation = true
        req.contextualStrings = contextual
        if recognizer?.supportsOnDeviceRecognition == true {
            req.requiresOnDeviceRecognition = true
        }
        request = req
        mode = newMode
        bestText = ""
        partial = ""
        listenStart = Date()
        lastChange = Date()
        if newMode == .listen { state = .listening }
        tap.setRequest(req)
        recognitionTask = recognizer?.recognitionTask(with: req) { [weak self] result, error in
            let text = result?.bestTranscription.formattedString
            let isFinal = result?.isFinal ?? false
            DispatchQueue.main.async {
                self?.recognized(req, text: text, isFinal: isFinal, error: error)
            }
        }
        startTicking()
    }

    private func recognized(_ req: SFSpeechAudioBufferRecognitionRequest, text: String?, isFinal: Bool, error: Error?) {
        guard req === request else { return }
        if let text = text {
            switch mode {
            case .wake:
                if handleWakeText(text) { return }
            case .listen:
                let words = afterWakePhrase(text)
                if words != bestText {
                    bestText = words
                    partial = words
                    lastChange = Date()
                }
                if isFinal {
                    finishListening(with: bestText.isEmpty ? nil : bestText)
                    return
                }
            case .none:
                return
            }
        }
        if error != nil || isFinal {
            switch mode {
            case .listen:
                finishListening(with: bestText.isEmpty ? nil : bestText)
            case .wake:
                let quick = Date().timeIntervalSince(listenStart) < 2
                wakeFailures = quick ? wakeFailures + 1 : 0
                restartWake(after: wakeFailures > 3 ? 10 : 0.5)
            case .none:
                break
            }
        }
    }

    private func startTicking() {
        tickTimer?.invalidate()
        tickTimer = Timer.scheduledTimer(withTimeInterval: 0.2, repeats: true) { [weak self] _ in
            self?.tick()
        }
    }

    private func tick() {
        let now = Date()
        switch mode {
        case .listen:
            if bestText.trimmingCharacters(in: .whitespaces).isEmpty {
                if now.timeIntervalSince(listenStart) > window { finishListening(with: nil) }
            } else if now.timeIntervalSince(lastChange) > endSilence || now.timeIntervalSince(listenStart) > 90 {
                finishListening(with: bestText)
            }
        case .wake:
            if now.timeIntervalSince(listenStart) > 50 { restartWake(after: 0) }
        case .none:
            tickTimer?.invalidate()
            tickTimer = nil
        }
    }

    private func finishListening(with text: String?, silent: Bool = false) {
        guard mode == .listen else { return }
        let completion = listenCompletion
        listenCompletion = nil
        cancelRecognition()
        level = 0
        if state == .listening { state = .idle }
        let cleaned = text?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        if !silent { earcons.play(cleaned.isEmpty ? .cancel : .sent) }
        completion?(cleaned.isEmpty ? nil : cleaned)
        if mode == .none && state == .idle && !synth.isSpeaking { startWakeIfNeeded() }
    }

    private func cancelRecognition() {
        tickTimer?.invalidate()
        tickTimer = nil
        tap.setRequest(nil)
        request?.endAudio()
        recognitionTask?.cancel()
        request = nil
        recognitionTask = nil
        mode = .none
        partial = ""
    }

    // MARK: - Wake phrase

    private func startWakeIfNeeded() {
        guard state == .idle, mode == .none, wakePhrase != nil, tapInstalled,
              recognizer?.isAvailable == true else { return }
        beginRecognition(.wake)
    }

    private func restartWake(after delay: TimeInterval) {
        if mode == .wake { cancelRecognition() }
        wakeRestart?.cancel()
        let work = DispatchWorkItem { [weak self] in self?.startWakeIfNeeded() }
        wakeRestart = work
        DispatchQueue.main.asyncAfter(deadline: .now() + delay, execute: work)
    }

    private func pauseWake() {
        wakeRestart?.cancel()
        if mode == .wake { cancelRecognition() }
    }

    /// Returns true if the wake phrase was heard and we switched to listening.
    private func handleWakeText(_ text: String) -> Bool {
        guard wakePhraseRange(in: text) != nil else {
            if text.count > 400 { restartWake(after: 0.1) }
            return false
        }
        wakeFailures = 0
        mode = .listen
        state = .listening
        window = 8
        listenStart = Date()
        lastChange = Date()
        bestText = afterWakePhrase(text)
        partial = bestText
        listenCompletion = { [weak self] words in self?.onWake?(words) }
        earcons.play(.listen)
        return true
    }

    private func wakePhraseRange(in text: String) -> Range<String.Index>? {
        guard let phrase = wakePhrase else { return nil }
        // Same length as text, so ranges line up: lowercase ASCII-ish, punctuation to spaces.
        let cleaned = String(text.lowercased().map { $0.isLetter || $0.isNumber ? $0 : " " })
        guard cleaned.count == text.count else { return nil }
        var candidates = [phrase]
        let words = phrase.split(separator: " ")
        if words.count >= 2 {
            let rest = words.dropFirst().joined(separator: " ")
            for alt in ["hey", "hay", "hi", "okay", "ok"] where alt != String(words[0]) {
                candidates.append("\(alt) \(rest)")
            }
        }
        for candidate in candidates {
            if let r = cleaned.range(of: candidate, options: .backwards) {
                let start = text.index(text.startIndex, offsetBy: cleaned.distance(from: cleaned.startIndex, to: r.lowerBound))
                let end = text.index(text.startIndex, offsetBy: cleaned.distance(from: cleaned.startIndex, to: r.upperBound))
                return start..<end
            }
        }
        return nil
    }

    private func afterWakePhrase(_ text: String) -> String {
        guard let r = wakePhraseRange(in: text) else { return text }
        return String(text[r.upperBound...])
            .trimmingCharacters(in: CharacterSet.whitespacesAndNewlines.union(.punctuationCharacters))
    }
}
