// Save one image of a multi-image HEIC as PNG. Usage: swift extract_image.swift <in.heic> <index> <out.png>
import Foundation
import ImageIO
import UniformTypeIdentifiers

let args = CommandLine.arguments
let source = CGImageSourceCreateWithURL(URL(fileURLWithPath: args[1]) as CFURL, nil)!
let image = CGImageSourceCreateImageAtIndex(source, Int(args[2])!, nil)!
let destination = CGImageDestinationCreateWithURL(URL(fileURLWithPath: args[3]) as CFURL, UTType.png.identifier as CFString, 1, nil)!
CGImageDestinationAddImage(destination, image, nil)
print(CGImageDestinationFinalize(destination) ? "saved \(image.width)x\(image.height)" : "failed")
