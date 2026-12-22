// Recognize one PNG received on stdin using the local macOS Vision framework.
ObjC.import("Foundation");
ObjC.import("Vision");

function run() {
    const data = $.NSFileHandle.fileHandleWithStandardInput.readDataToEndOfFile;
    const request = $.VNRecognizeTextRequest.alloc.init;
    request.recognitionLevel = 0; // VNRequestTextRecognitionLevelAccurate
    request.recognitionLanguages = ["zh-Hans", "en-US"];
    request.usesLanguageCorrection = false;
    const handler = $.VNImageRequestHandler.alloc.initWithDataOptions(data, $({}));
    const requests = $.NSMutableArray.alloc.init;
    requests.addObject(request);
    const error = Ref();
    if (!handler.performRequestsError(requests, error)) {
        throw new Error("本机 Vision 未完成文字识别");
    }
    const lines = [];
    for (let i = 0; i < request.results.count; i++) {
        const candidates = request.results.objectAtIndex(i).topCandidates(1);
        if (candidates.count) {
            lines.push(ObjC.unwrap(candidates.objectAtIndex(0).string));
        }
    }
    return lines.join("\n");
}
