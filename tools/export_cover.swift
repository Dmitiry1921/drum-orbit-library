import Foundation
import CryptoKit
import ImageIO
import UniformTypeIdentifiers

// The console tool keeps native validation messages without initializing app preferences/UI.
func L(_ key:String)->String {key}
func LF(_ key:String,_ arguments:CVarArg...)->String {String(format:key,arguments:arguments)}

// This console process never creates a Session or an audio player.
@main enum CoverExporter {
    static func main() async {
        do {
            let args=CommandLine.arguments
            guard args.count==4 else{throw SongFailure.invalid("Usage: export-cover PACKAGE EXPECTED_SHA256 NEW_JPEG")}
            let input=URL(fileURLWithPath:args[1]),output=URL(fileURLWithPath:args[3]),expected=args[2]
            let values=try input.resourceValues(forKeys:[.isRegularFileKey,.isSymbolicLinkKey,.fileSizeKey])
            guard values.isRegularFile==true,values.isSymbolicLink != true,
                  let size=values.fileSize,(1...SongLoader.maxSize).contains(size),
                  expected.range(of:"^[0-9a-f]{64}$",options:.regularExpression) != nil,
                  !FileManager.default.fileExists(atPath:output.path) else{throw SongFailure.invalid("Invalid input, hash or existing output")}
            func digest(_ data:Data)->String {SHA256.hash(data:data).map{String(format:"%02x",$0)}.joined()}
            guard digest(try Data(contentsOf:input,options:.alwaysMapped))==expected else{throw SongFailure.invalid("Package hash mismatch")}
            let cache=FileManager.default.temporaryDirectory.appendingPathComponent("drum-cover-"+UUID().uuidString,isDirectory:true)
            try FileManager.default.createDirectory(at:cache,withIntermediateDirectories:true)
            defer{try? FileManager.default.removeItem(at:cache)}
            setenv("DRUM_ORBIT_AGENT_CACHE",cache.path,1)
            let (package,chart,video)=try SongLoader.load(input)
            guard let songId=package.songId,!songId.trimmingCharacters(in:.whitespacesAndNewlines).isEmpty,
                  songId.utf8.count<=200,let revision=package.revision,(1...1_000_000).contains(revision) else{throw SongFailure.invalid("Package needs a stable songId and revision")}
            let media = try await NativeMedia.prepare(video,chart:chart,offset:package.videoOffsetSeconds,sync:package.syncSettings ?? .init())
            // The library card uses a small copy of the full-resolution player poster (copyLibraryPoster).
            try NativeMedia.copyLibraryPoster(from:video,id:"cover")
            let jpeg=NativeMedia.libraryPoster("cover")
            guard let image=NativeMedia.poster(jpeg),image.width>0,image.height>0,
                  max(image.width,image.height)<=480,  // copyLibraryPoster caps the longer side at 480 (a square video gives 480×480)
                  
                  let source=CGImageSourceCreateWithURL(jpeg as CFURL,nil),
                  CGImageSourceGetType(source) as String? == UTType.jpeg.identifier else{throw SongFailure.invalid("Cover is invalid or has no visible content")}
            let data=try Data(contentsOf:jpeg)
            guard (1...1048576).contains(data.count),
                  digest(try Data(contentsOf:input,options:.alwaysMapped))==expected else{throw SongFailure.invalid("Cover too large or package changed")}
            try data.write(to:output,options:.withoutOverwriting)
            let legacy=package.title.components(separatedBy:" — ")
            var result:[String:Any] = ["sourceSha256":expected,"songId":songId,"revision":revision,
                "cover":["sizeBytes":data.count,"sha256":digest(data),"width":image.width,"height":image.height,"mimeType":"image/jpeg"],
                "title":package.trackTitle ?? legacy[0],"artist":package.artist ?? (legacy.count==2 ? legacy[1]:""),
                "durationSeconds":media.duration,
                "path":output.path]
            if media.height>0 {result["videoHeight"]=media.height}
            if let difficulty=SongLoader.difficulty(package,chart:chart) {result["difficulty"]=difficulty}
            FileHandle.standardOutput.write(try JSONSerialization.data(withJSONObject:result,options:.sortedKeys))
        } catch {
            fputs("Cover export failed: \(error.localizedDescription)\n",stderr)
            exit(1)
        }
    }
}
