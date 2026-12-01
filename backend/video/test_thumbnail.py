from pathlib import Path
from types import SimpleNamespace

from thumbnail import ThumbnailGenerator

# Local test files
BASE_DIR = Path(__file__).resolve().parent.parent.parent
print(BASE_DIR)
FRAME_PATH = BASE_DIR / "thumbnails" / "frame_04.jpg"
OUTPUT_PATH = BASE_DIR / "thumbnails" / "test_thumbnail.jpg"

# Set False to test without any external API calls.
# Set True to try Pollinations for an AI background.
ENABLE_AI_BACKGROUND = False

# No database or application configuration needed.
settings = SimpleNamespace(
    POLLINATIONS_ENABLED=ENABLE_AI_BACKGROUND
)

def main():
    if not FRAME_PATH.exists():
        raise FileNotFoundError(
            f"Input frame not found: {FRAME_PATH}"
        )

    generator = ThumbnailGenerator(settings)

    # result = generator.generate(
    #     frame_path=str(FRAME_PATH),
    #     text="THIS IS MY FIRST REEL",
    #     output_path=str(OUTPUT_PATH),
    #     ai_prompt=(
    #         "A cinematic futuristic AI world with neon lighting"
    #         if ENABLE_AI_BACKGROUND
    #         else None
    #     ),
    # )
    result = generator.apply_viral_filter(
        input_path=str(FRAME_PATH),
        output_path=str(OUTPUT_PATH),
    )
    print("Thumbnail generated successfully!")
    print("Output:", result)
    # print("File exists:", Path(result).exists())

if __name__ == "__main__":
    main()