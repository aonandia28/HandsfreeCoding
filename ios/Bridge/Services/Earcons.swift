import AVFoundation

/// Short synthesized tones so you know what the app is doing without looking.
final class EarconPlayer {
    enum Tone {
        case listen   // mic open: rising two notes
        case sent     // your reply went out: single high blip
        case cancel   // nothing heard / cancelled: falling two notes
        case error    // something failed: two low pulses
        case chime    // connected / away on
    }

    let node = AVAudioPlayerNode()
    let format = AVAudioFormat(standardFormatWithSampleRate: 44100, channels: 1)!
    private var cache: [Tone: AVAudioPCMBuffer] = [:]

    func attach(to engine: AVAudioEngine) {
        engine.attach(node)
        engine.connect(node, to: engine.mainMixerNode, format: format)
    }

    func play(_ tone: Tone) {
        guard let engine = node.engine, engine.isRunning, let buffer = buffer(for: tone) else { return }
        node.scheduleBuffer(buffer, at: nil, options: [], completionHandler: nil)
        if !node.isPlaying { node.play() }
    }

    private func buffer(for tone: Tone) -> AVAudioPCMBuffer? {
        if let cached = cache[tone] { return cached }
        let notes: [(freq: Double, dur: Double)]
        switch tone {
        case .listen: notes = [(660, 0.07), (880, 0.10)]
        case .sent: notes = [(988, 0.07)]
        case .cancel: notes = [(660, 0.07), (440, 0.11)]
        case .error: notes = [(330, 0.12), (0, 0.06), (330, 0.12)]
        case .chime: notes = [(523, 0.08), (784, 0.14)]
        }
        let sampleRate = format.sampleRate
        let total = notes.reduce(0) { $0 + Int($1.dur * sampleRate) }
        guard total > 0, let buffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: AVAudioFrameCount(total)),
              let out = buffer.floatChannelData?[0] else { return nil }
        buffer.frameLength = AVAudioFrameCount(total)
        var index = 0
        for note in notes {
            let count = Int(note.dur * sampleRate)
            let fade = max(1, min(Int(0.008 * sampleRate), count / 2))
            for i in 0..<count {
                var envelope: Float = 1
                if i < fade {
                    envelope = Float(i) / Float(fade)
                } else if i > count - fade {
                    envelope = Float(count - i) / Float(fade)
                }
                let phase = 2.0 * Double.pi * note.freq * Double(i) / sampleRate
                out[index + i] = note.freq > 0 ? Float(sin(phase)) * 0.22 * envelope : 0
            }
            index += count
        }
        cache[tone] = buffer
        return buffer
    }
}
