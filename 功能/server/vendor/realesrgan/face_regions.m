// Print Vision face rectangles in normalized top-left image coordinates.
// Build on macOS with clang -arch arm64 -arch x86_64 -fobjc-arc -framework Foundation
// -framework Vision face_regions.m -o face_regions
#import <Foundation/Foundation.h>
#import <Vision/Vision.h>

// Feature envelopes are expressed in the same image coordinates as the face.
static void printFeature(VNFaceLandmarkRegion2D *region, CGRect face) {
    if (!region.pointCount) return;
    const CGPoint *points = region.normalizedPoints;
    CGFloat left = 1, right = 0, bottom = 1, top = 0;
    for (NSUInteger i = 0; i < region.pointCount; ++i) {
        left = MIN(left, points[i].x); right = MAX(right, points[i].x);
        bottom = MIN(bottom, points[i].y); top = MAX(top, points[i].y);
    }
    printf(" %.7f %.7f %.7f %.7f", face.origin.x + left * face.size.width,
           1 - (face.origin.y + top * face.size.height),
           (right-left) * face.size.width, (top-bottom) * face.size.height);
}

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        if (argc != 2) return 2;
        NSURL *url = [NSURL fileURLWithPath:[NSString stringWithUTF8String:argv[1]]];
        VNDetectFaceLandmarksRequest *request = [VNDetectFaceLandmarksRequest new];
        VNImageRequestHandler *handler = [[VNImageRequestHandler alloc] initWithURL:url options:@{}];
        if (![handler performRequests:@[request] error:nil]) return 1;
        for (VNFaceObservation *face in request.results) {
            CGRect box = face.boundingBox;
            printf("%.7f %.7f %.7f %.7f", box.origin.x, 1-CGRectGetMaxY(box),
                   box.size.width, box.size.height);
            printFeature(face.landmarks.leftEye, box);
            printFeature(face.landmarks.rightEye, box);
            printFeature(face.landmarks.leftEyebrow, box);
            printFeature(face.landmarks.rightEyebrow, box);
            printFeature(face.landmarks.outerLips, box);
            putchar('\n');
        }
        return 0;
    }
}
