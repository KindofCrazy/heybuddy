"""One explicit real image request before running the course evaluation."""

import argparse
import asyncio
import io
from pathlib import Path

from live_provider import MODEL, open_live
from PIL import Image, ImageDraw, ImageFont

from personal_agent.archive.models import ArchiveError
from personal_agent.evaluation.heybuddy_bench.experiment import write_json
from personal_agent.evaluation.runner import EvaluationLimit


async def run(args) -> int:
    result_file = args.root / "vision-probe.json"
    try:
        async with open_live(args.root, args.config_dir) as (model, budget):
            if result_file.exists():
                raise ArchiveError("course_vision_probe_already_recorded")
            pixels = Image.new("RGB", (850, 300), "#fff9e9")
            draw = ImageDraw.Draw(pixels)
            draw.text(
                (40, 80), "BIRCH LANTERN 7304", fill="#132934", font=ImageFont.load_default(size=48)
            )
            buffer = io.BytesIO()
            pixels.save(buffer, format="PNG")
            description = await model.describe(buffer.getvalue())
            observed = "7304" in description and "birch lantern" in description.casefold()
            result = {
                "model": MODEL,
                "passed": observed,
                "description": description,
                "usage": budget.state(),
            }
            write_json(result_file, result)
            print(f"vision_probe model={MODEL} passed={observed} requests={budget.requests}")
            return 0 if observed else 1
    except (ArchiveError, EvaluationLimit) as error:
        print(f"vision_probe error={error}")
        return 2


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--config-dir", type=Path, required=True)
    parser.add_argument("--live", action="store_true", required=True)
    raise SystemExit(asyncio.run(run(parser.parse_args())))


if __name__ == "__main__":
    main()
