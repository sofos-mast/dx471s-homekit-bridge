// Διαβάζει H.264 Annex-B από το stdin και γράφει την τελευταία εικόνα ως JPEG στο stdout.
import Foundation
import VideoToolbox
import CoreImage
let data = [UInt8](FileHandle.standardInput.readDataToEndOfFile())
var starts: [(Int, Int)] = []
var i = 0
while i + 3 <= data.count {
  if data[i] == 0 && data[i+1] == 0 && data[i+2] == 1 { starts.append(((i > 0 && data[i-1] == 0) ? i-1 : i, i+3)); i += 3 } else { i += 1 }
}
var sps: [UInt8]?, pps: [UInt8]?, fmt: CMVideoFormatDescription?, session: VTDecompressionSession?, last: CVPixelBuffer?
for (k, s) in starts.enumerated() {
  let end = k + 1 < starts.count ? starts[k+1].0 : data.count
  if s.1 >= end { continue }
  let nal = Array(data[s.1..<end]); let t = nal[0] & 31
  if t == 7 { if sps != nil && sps! != nal { fmt = nil; session = nil }; sps = nal; continue }
  if t == 8 { pps = nal; continue }
  guard t == 1 || t == 5, let a = sps, let b = pps else { continue }
  if fmt == nil {
    a.withUnsafeBufferPointer { pa in b.withUnsafeBufferPointer { pb in
      _ = CMVideoFormatDescriptionCreateFromH264ParameterSets(allocator: nil, parameterSetCount: 2,
        parameterSetPointers: [pa.baseAddress!, pb.baseAddress!], parameterSetSizes: [a.count, b.count],
        nalUnitHeaderLength: 4, formatDescriptionOut: &fmt) } }
    guard let f = fmt else { continue }
    VTDecompressionSessionCreate(allocator: nil, formatDescription: f, decoderSpecification: nil,
      imageBufferAttributes: nil, outputCallback: nil, decompressionSessionOut: &session)
  }
  guard let f = fmt, let ses = session else { continue }
  let n = UInt32(nal.count)
  let av = [UInt8(n >> 24), UInt8(n >> 16 & 255), UInt8(n >> 8 & 255), UInt8(n & 255)] + nal
  var bb: CMBlockBuffer?
  CMBlockBufferCreateWithMemoryBlock(allocator: nil, memoryBlock: nil, blockLength: av.count, blockAllocator: nil,
    customBlockSource: nil, offsetToData: 0, dataLength: av.count, flags: 0, blockBufferOut: &bb)
  guard let block = bb else { continue }
  CMBlockBufferReplaceDataBytes(with: av, blockBuffer: block, offsetIntoDestination: 0, dataLength: av.count)
  var sb: CMSampleBuffer?; var size = av.count
  CMSampleBufferCreateReady(allocator: nil, dataBuffer: block, formatDescription: f, sampleCount: 1,
    sampleTimingEntryCount: 0, sampleTimingArray: nil, sampleSizeEntryCount: 1, sampleSizeArray: &size, sampleBufferOut: &sb)
  guard let sample = sb else { continue }
  VTDecompressionSessionDecodeFrame(ses, sampleBuffer: sample, flags: [], infoFlagsOut: nil) { st, _, img, _, _ in
    if st == noErr, let img = img { last = img }
  }
  VTDecompressionSessionWaitForAsynchronousFrames(ses)
}
guard let img = last, let jpg = CIContext().jpegRepresentation(of: CIImage(cvPixelBuffer: img),
  colorSpace: CGColorSpace(name: CGColorSpace.sRGB)!) else { exit(1) }
FileHandle.standardOutput.write(jpg)
