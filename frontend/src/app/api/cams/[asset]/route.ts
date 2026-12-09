import { readFile } from "node:fs/promises"
import path from "node:path"
import { NextResponse } from "next/server"

export const runtime = "nodejs"
export const dynamic = "force-dynamic"

export async function GET(_request: Request, context: { params: Promise<{ asset: string }> }) {
  const { asset } = await context.params
  if (asset !== "image" && asset !== "status") {
    return new NextResponse(null, { status: 404 })
  }
  const filename = asset === "image" ? "latest.png" : "latest.json"
  try {
    const content = await readFile(path.join(process.cwd(), "data", "cams", filename))
    return new NextResponse(content, {
      headers: {
        "Content-Type": asset === "image" ? "image/png" : "application/json; charset=utf-8",
        "Cache-Control": "public, max-age=300, stale-while-revalidate=3600",
      },
    })
  } catch {
    return NextResponse.json({ error: "CAMS analysis has not been published" }, { status: 503 })
  }
}
