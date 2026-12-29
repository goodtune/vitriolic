"""
Tests for YouTube thumbnail management functionality.
"""

import base64
import io
import os
from unittest.mock import PropertyMock, patch

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from PIL import Image

from tournamentcontrol.competition import utils
from tournamentcontrol.competition._mediaupload import MediaMemoryUpload
from tournamentcontrol.competition.forms import ThumbnailImageField
from tournamentcontrol.competition.tasks import (
    set_live_stream_event_thumbnail,
    set_youtube_thumbnail,
)
from tournamentcontrol.competition.tests.factories import (
    LiveStreamEventFactory,
    MatchFactory,
    SeasonFactory,
)
from tournamentcontrol.competition.utils import (
    YOUTUBE_THUMBNAIL_MAX_BYTES,
    create_thumbnail_preview,
    fit_youtube_thumbnail,
)


class MediaMemoryUploadTestCase(TestCase):
    """Test the MediaMemoryUpload class."""

    def setUp(self):
        super().setUp()
        self.image_data = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01\r\n-\xdb\x00\x00\x00\x00IEND\xaeB`\x82"
        self.mimetype = "image/png"

    @patch("magic.from_buffer")
    def test_media_memory_upload_creation(self, mock_magic):
        """Test creating MediaMemoryUpload with binary data."""
        mock_magic.return_value = self.mimetype
        upload = MediaMemoryUpload(self.image_data)

        self.assertEqual(upload.mimetype(), self.mimetype)
        self.assertEqual(upload.size(), len(self.image_data))
        self.assertIs(upload.resumable(), False)
        self.assertIs(upload.has_stream(), True)

    @patch("magic.from_buffer")
    def test_media_memory_upload_resumable(self, mock_magic):
        """Test creating resumable MediaMemoryUpload."""
        mock_magic.return_value = self.mimetype
        upload = MediaMemoryUpload(self.image_data, resumable=True)
        self.assertIs(upload.resumable(), True)

    @patch("magic.from_buffer")
    def test_getbytes(self, mock_magic):
        """Test getting bytes from upload."""
        mock_magic.return_value = self.mimetype
        upload = MediaMemoryUpload(self.image_data)

        # Get first 10 bytes
        chunk = upload.getbytes(0, 10)
        self.assertEqual(chunk, self.image_data[:10])

        # Get middle chunk
        chunk = upload.getbytes(5, 15)
        self.assertEqual(chunk, self.image_data[5:15])

    @patch("magic.from_buffer")
    def test_auto_detect_mimetype(self, mock_magic):
        """Test auto-detecting MIME type when creating MediaMemoryUpload."""
        mock_magic.return_value = "image/png"
        upload = MediaMemoryUpload(self.image_data)

        self.assertEqual(upload.mimetype(), "image/png")
        mock_magic.assert_called_once_with(self.image_data, mime=True)


class SeasonThumbnailTestCase(TestCase):
    """Test Season thumbnail functionality."""

    def setUp(self):
        super().setUp()
        self.season = SeasonFactory()
        self.image_data = b"fake image data"
        self.mimetype = "image/jpeg"

    def test_set_thumbnail_image(self):
        """Test setting thumbnail image on season."""
        self.season.live_stream_thumbnail_image = self.image_data
        self.season.save()

        self.season.refresh_from_db()
        self.assertEqual(self.season.live_stream_thumbnail_image, self.image_data)

    @patch("magic.from_buffer")
    def test_get_thumbnail_media_upload(self, mock_magic):
        """Test getting MediaMemoryUpload from season."""
        mock_magic.return_value = self.mimetype

        self.season.live_stream_thumbnail_image = self.image_data
        self.season.save()

        upload = self.season.get_thumbnail_media_upload()

        self.assertIsInstance(upload, MediaMemoryUpload)
        self.assertEqual(upload.mimetype(), self.mimetype)

    def test_get_thumbnail_media_upload_no_image(self):
        """Test getting MediaMemoryUpload when no image is set."""
        upload = self.season.get_thumbnail_media_upload()

        self.assertIsNone(upload)


class MatchThumbnailTestCase(TestCase):
    """Test Match thumbnail functionality."""

    def setUp(self):
        super().setUp()
        self.season = SeasonFactory()
        self.match = MatchFactory(stage__division__season=self.season)
        self.image_data = b"fake image data"
        self.mimetype = "image/jpeg"
        self.season_image_data = b"season image data"
        self.season_mimetype = "image/png"

    @patch("magic.from_buffer")
    def test_get_thumbnail_media_upload_match_specific(self, mock_magic):
        """Test getting MediaMemoryUpload from match with its own thumbnail."""
        mock_magic.return_value = self.mimetype

        self.match.live_stream_thumbnail_image = self.image_data
        self.match.save()

        upload = self.match.get_thumbnail_media_upload()

        self.assertIsInstance(upload, MediaMemoryUpload)
        self.assertEqual(upload.mimetype(), self.mimetype)
        self.assertEqual(upload.size(), len(self.image_data))

    @patch("magic.from_buffer")
    def test_get_thumbnail_media_upload_fallback_to_season(self, mock_magic):
        """Test getting MediaMemoryUpload falling back to season thumbnail."""
        mock_magic.return_value = self.season_mimetype

        # Set season thumbnail
        self.season.live_stream_thumbnail_image = self.season_image_data
        self.season.save()

        # Match has no thumbnail
        upload = self.match.get_thumbnail_media_upload()

        self.assertIsInstance(upload, MediaMemoryUpload)
        self.assertEqual(upload.mimetype(), self.season_mimetype)
        self.assertEqual(upload.size(), len(self.season_image_data))

    def test_get_thumbnail_media_upload_no_thumbnail(self):
        """Test getting MediaMemoryUpload when neither match nor season has thumbnail."""
        upload = self.match.get_thumbnail_media_upload()

        self.assertIsNone(upload)

    @patch("magic.from_buffer")
    def test_match_thumbnail_priority_over_season(self, mock_magic):
        """Test that match thumbnail takes priority over season thumbnail."""

        # Mock magic to return different values based on input
        def mock_magic_side_effect(data, mime=True):
            if data == self.image_data:
                return self.mimetype
            elif data == self.season_image_data:
                return self.season_mimetype
            return "application/octet-stream"

        mock_magic.side_effect = mock_magic_side_effect

        # Set both season and match thumbnails
        self.season.live_stream_thumbnail_image = self.season_image_data
        self.season.save()

        self.match.live_stream_thumbnail_image = self.image_data
        self.match.save()

        upload = self.match.get_thumbnail_media_upload()

        # Should use match thumbnail, not season
        self.assertEqual(upload.mimetype(), self.mimetype)
        self.assertEqual(upload.size(), len(self.image_data))


class ThumbnailPreviewTestCase(TestCase):
    """Test PIL-based thumbnail preview functionality."""

    def setUp(self):
        super().setUp()
        # Create a small test image
        self.test_image = Image.new("RGB", (100, 100), color="red")
        self.image_buffer = io.BytesIO()
        self.test_image.save(self.image_buffer, format="PNG")
        self.image_data = self.image_buffer.getvalue()

        # Create a large test image
        self.large_image = Image.new("RGB", (2000, 1500), color="blue")
        self.large_buffer = io.BytesIO()
        self.large_image.save(self.large_buffer, format="JPEG")
        self.large_image_data = self.large_buffer.getvalue()

    def assertJPEGDataURL(self, result):
        """The data URL is the preview's bytes as a base64 JPEG."""
        encoded = base64.b64encode(result.image_data).decode()
        self.assertEqual(result.to_data_url(), f"data:image/jpeg;base64,{encoded}")
        self.assertEqual(Image.open(io.BytesIO(result.image_data)).format, "JPEG")

    def test_create_thumbnail_preview_success(self):
        """Test successful creation of thumbnail preview."""
        result = create_thumbnail_preview(self.image_data)

        self.assertIsInstance(result.image_data, bytes)
        self.assertEqual(result.original_mime_type, "image/png")
        self.assertJPEGDataURL(result)

    def test_create_thumbnail_preview_large_image(self):
        """Test thumbnail preview creation with large image."""
        result = create_thumbnail_preview(
            self.large_image_data, max_width=640, max_height=480
        )

        self.assertIsInstance(result.image_data, bytes)
        self.assertEqual(result.original_mime_type, "image/jpeg")
        self.assertJPEGDataURL(result)

        # Verify the preview is smaller than original
        self.assertLess(len(result.image_data), len(self.large_image_data))

    def test_create_thumbnail_preview_rgba_conversion(self):
        """Test that RGBA images are properly converted to RGB."""
        rgba_image = Image.new(
            "RGBA", (100, 100), color=(255, 0, 0, 128)
        )  # Semi-transparent red
        rgba_buffer = io.BytesIO()
        rgba_image.save(rgba_buffer, format="PNG")
        rgba_data = rgba_buffer.getvalue()

        result = create_thumbnail_preview(rgba_data)

        self.assertIsInstance(result.image_data, bytes)
        self.assertEqual(result.original_mime_type, "image/png")
        self.assertJPEGDataURL(result)
        self.assertEqual(Image.open(io.BytesIO(result.image_data)).mode, "RGB")

    def test_create_thumbnail_preview_custom_quality(self):
        """Test thumbnail creation with custom quality settings."""
        result_high = create_thumbnail_preview(self.image_data, quality=95)
        result_low = create_thumbnail_preview(self.image_data, quality=50)

        self.assertIsInstance(result_high.image_data, bytes)
        self.assertIsInstance(result_low.image_data, bytes)
        # Lower quality should result in smaller file
        self.assertLess(len(result_low.image_data), len(result_high.image_data))

    def test_create_thumbnail_preview_invalid_data(self):
        """Test thumbnail creation with invalid image data."""
        invalid_data = b"not an image"
        result = create_thumbnail_preview(invalid_data)

        self.assertIsNone(result.image_data)
        self.assertIsNone(result.original_mime_type)

        # Test data URL generation with invalid data
        data_url = result.to_data_url()
        self.assertIsNone(data_url)

    def test_create_thumbnail_preview_aspect_ratio_preservation(self):
        """Test that aspect ratio is preserved during thumbnail creation."""
        # Create a wide image (2:1 aspect ratio)
        wide_image = Image.new("RGB", (200, 100), color="green")
        wide_buffer = io.BytesIO()
        wide_image.save(wide_buffer, format="JPEG")
        wide_data = wide_buffer.getvalue()

        result = create_thumbnail_preview(wide_data, max_width=640, max_height=480)

        self.assertIsInstance(result.image_data, bytes)
        self.assertJPEGDataURL(result)

        # Now we can easily verify the actual dimensions by decoding the image data
        result_image = Image.open(io.BytesIO(result.image_data))
        result_width, result_height = result_image.size

        # Verify aspect ratio is preserved (2:1 ratio)
        aspect_ratio = result_width / result_height
        self.assertAlmostEqual(aspect_ratio, 2.0, places=1)

        # Verify it fits within the specified bounds
        self.assertLessEqual(result_width, 640)
        self.assertLessEqual(result_height, 480)


def noise_png(width=1400, height=800):
    """A PNG that barely compresses: about 3 MB at the default size."""
    image = Image.frombytes("RGB", (width, height), os.urandom(width * height * 3))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def small_png():
    buffer = io.BytesIO()
    Image.new("RGB", (100, 100), color="red").save(buffer, format="PNG")
    return buffer.getvalue()


def uploaded(media_body):
    """The bytes and the decoded image of what was handed to YouTube."""
    data = bytes(media_body.getbytes(0, media_body.size()))
    return data, Image.open(io.BytesIO(data))


class FitYouTubeThumbnailTests(TestCase):
    """YouTube takes a thumbnail of at most 2 MB (#660)."""

    def test_image_under_the_limit_is_left_alone(self):
        data = small_png()
        self.assertIs(fit_youtube_thumbnail(data), data)

    def test_image_over_the_limit_becomes_a_smaller_jpeg(self):
        data = noise_png()
        self.assertGreater(len(data), 3 * 1024 * 1024)
        fitted = fit_youtube_thumbnail(data)
        image = Image.open(io.BytesIO(fitted))
        self.assertLessEqual(len(fitted), YOUTUBE_THUMBNAIL_MAX_BYTES)
        self.assertEqual((image.format, image.size), ("JPEG", (1260, 720)))

    def test_quality_is_lowered_until_it_fits(self):
        data = noise_png()
        best = create_thumbnail_preview(data, 1280, 720, quality=90).image_data
        worst = create_thumbnail_preview(data, 1280, 720, quality=30).image_data
        limit = (len(best) + len(worst)) // 2
        with (
            patch.object(utils, "YOUTUBE_THUMBNAIL_MAX_BYTES", limit),
            patch.object(
                utils, "create_thumbnail_preview", wraps=create_thumbnail_preview
            ) as encode,
        ):
            fitted = fit_youtube_thumbnail(data)
        self.assertLessEqual(len(fitted), limit)
        self.assertGreater(encode.call_count, 1)

    def test_what_cannot_be_read_as_an_image_does_not_fit(self):
        self.assertEqual(fit_youtube_thumbnail(os.urandom(3 * 1024 * 1024)), None)


@patch(
    "tournamentcontrol.competition.models.Season.youtube",
    new_callable=PropertyMock,
)
class SetYouTubeThumbnailTaskTests(TestCase):
    def setUp(self):
        super().setUp()
        self.match = MatchFactory.create(
            external_identifier="yt-1",
            stage__division__season__live_stream_client_id="client-id",
            stage__division__season__live_stream_client_secret="client-secret",
            stage__division__season__live_stream_refresh_token="refresh-token",
        )
        self.season = self.match.stage.division.season

    def media_body(self, youtube):
        set_thumbnail = youtube.return_value.thumbnails.return_value.set
        set_thumbnail.assert_called_once()
        self.assertEqual(set_thumbnail.call_args.kwargs["videoId"], "yt-1")
        return set_thumbnail.call_args.kwargs["media_body"]

    def test_oversized_match_thumbnail_is_fitted_before_it_is_sent(self, youtube):
        self.match.live_stream_thumbnail_image = noise_png()
        self.match.save()
        set_youtube_thumbnail(self.match.pk)
        data, image = uploaded(self.media_body(youtube))
        self.assertLessEqual(len(data), 2 * 1024 * 1024)
        self.assertEqual((image.format, image.size), ("JPEG", (1260, 720)))

    def test_oversized_season_thumbnail_is_fitted_too(self, youtube):
        self.season.live_stream_thumbnail_image = noise_png()
        self.season.save()
        set_youtube_thumbnail(self.match.pk)
        data, image = uploaded(self.media_body(youtube))
        self.assertLessEqual(len(data), 2 * 1024 * 1024)
        self.assertEqual(image.format, "JPEG")

    def test_thumbnail_under_the_limit_is_sent_as_stored(self, youtube):
        stored = small_png()
        self.match.live_stream_thumbnail_image = stored
        self.match.save()
        set_youtube_thumbnail(self.match.pk)
        data, _ = uploaded(self.media_body(youtube))
        self.assertEqual(data, stored)

    def test_thumbnail_that_cannot_be_fitted_is_logged_and_skipped(self, youtube):
        self.match.live_stream_thumbnail_image = os.urandom(3 * 1024 * 1024)
        self.match.save()
        with self.assertLogs("tournamentcontrol.competition", "WARNING") as logs:
            set_youtube_thumbnail(self.match.pk)
        self.assertEqual(
            [record.getMessage() for record in logs.records][-1],
            f"No thumbnail of match {self.match.pk} can be made to fit YouTube's "
            "limits; none was set.",
        )
        youtube.return_value.thumbnails.return_value.set.assert_not_called()

    def test_unfit_match_thumbnail_falls_back_to_the_season(self, youtube):
        stored = small_png()
        self.season.live_stream_thumbnail_image = stored
        self.season.save()
        self.match.live_stream_thumbnail_image = os.urandom(3 * 1024 * 1024)
        self.match.save()
        with self.assertLogs("tournamentcontrol.competition", "WARNING"):
            set_youtube_thumbnail(self.match.pk)
        data, _ = uploaded(self.media_body(youtube))
        self.assertEqual(data, stored)

    def test_match_with_no_thumbnail_at_all_is_still_an_error(self, youtube):
        with self.assertRaisesMessage(ValueError, "No thumbnail available"):
            set_youtube_thumbnail(self.match.pk)

    def test_oversized_event_thumbnail_is_fitted_before_it_is_sent(self, youtube):
        event = LiveStreamEventFactory.create(
            season=self.season,
            external_identifier="yt-1",
            live_stream_thumbnail_image=noise_png(),
        )
        set_live_stream_event_thumbnail(event.pk)
        data, image = uploaded(self.media_body(youtube))
        self.assertLessEqual(len(data), 2 * 1024 * 1024)
        self.assertEqual(image.format, "JPEG")


class ThumbnailImageFieldTests(TestCase):
    """An oversized upload is fitted when it is saved, so none is stored."""

    def clean(self, data, content_type="image/png"):
        upload = SimpleUploadedFile("thumbnail.png", data, content_type=content_type)
        return ThumbnailImageField().clean(upload)

    def test_oversized_upload_is_stored_as_a_fitted_jpeg(self):
        cleaned = self.clean(noise_png())
        image = Image.open(io.BytesIO(cleaned))
        self.assertLessEqual(len(cleaned), 2 * 1024 * 1024)
        self.assertEqual((image.format, image.size), ("JPEG", (1260, 720)))

    def test_upload_under_the_limit_is_stored_as_uploaded(self):
        data = small_png()
        self.assertEqual(self.clean(data), data)

    def test_oversized_upload_that_is_no_image_is_refused(self):
        with self.assertRaisesMessage(
            ValidationError,
            "This file is over the 2 MB that YouTube accepts and could not be "
            "resized. Upload a JPEG, PNG or GIF image.",
        ):
            self.clean(os.urandom(3 * 1024 * 1024))
