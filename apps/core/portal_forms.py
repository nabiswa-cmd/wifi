from io import BytesIO
import re
import uuid

from django import forms
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import UploadedFile
from PIL import Image, UnidentifiedImageError

from .models import CustomerPortalConfiguration

MAX_PORTAL_LOGO_SIZE = 2 * 1024 * 1024
MAX_PORTAL_LOGO_PIXELS = 4_000_000
MAX_PORTAL_BACKGROUND_SIZE = 5 * 1024 * 1024
MAX_PORTAL_BACKGROUND_PIXELS = 16_000_000


class CustomerPortalConfigurationForm(forms.ModelForm):
    class Meta:
        model = CustomerPortalConfiguration
        fields = (
            'draft_business_name',
            'draft_welcome_message',
            'draft_payment_instructions',
            'draft_terms',
            'draft_support_phone',
            'draft_support_email',
            'draft_support_info',
            'draft_location',
            'draft_primary_color',
            'draft_layout',
            'draft_logo',
            'draft_background_image',
            'draft_dark_background_image',
        )
        widgets = {
            'draft_payment_instructions': forms.Textarea(attrs={'rows': 3}),
            'draft_terms': forms.Textarea(attrs={'rows': 4}),
            'draft_support_info': forms.Textarea(attrs={'rows': 3}),
        }
        labels = {
            'draft_business_name': 'Business or ISP name',
            'draft_location': 'Business location',
            'draft_background_image': 'Light-mode background image',
            'draft_dark_background_image': 'Dark-mode background image',
        }
        help_texts = {
            'draft_logo': 'PNG, JPEG, or WEBP; maximum 2 MB. Images are re-encoded to remove metadata.',
            'draft_background_image': (
                'Used in light mode. PNG, JPEG, or WEBP; maximum 5 MB. '
                'The image is resized and re-encoded as JPEG.'
            ),
            'draft_dark_background_image': (
                'Used in dark mode. PNG, JPEG, or WEBP; maximum 5 MB. '
                'The image is resized and re-encoded as JPEG.'
            ),
            'draft_business_name': 'Shown on your tenant portal and footer. You can update it later.',
        }

    def clean_draft_primary_color(self):
        color = self.cleaned_data['draft_primary_color']
        if not re.fullmatch(r'#[0-9A-Fa-f]{6}', color):
            raise ValidationError('Enter a six-digit hex color, such as #0B5D58.')
        return color.upper()

    def clean_draft_logo(self):
        return self._clean_image(
            'draft_logo',
            max_size=MAX_PORTAL_LOGO_SIZE,
            max_pixels=MAX_PORTAL_LOGO_PIXELS,
            output_format='PNG',
        )

    def clean_draft_background_image(self):
        return self._clean_image(
            'draft_background_image',
            max_size=MAX_PORTAL_BACKGROUND_SIZE,
            max_pixels=MAX_PORTAL_BACKGROUND_PIXELS,
            output_format='JPEG',
        )

    def clean_draft_dark_background_image(self):
        return self._clean_image(
            'draft_dark_background_image',
            max_size=MAX_PORTAL_BACKGROUND_SIZE,
            max_pixels=MAX_PORTAL_BACKGROUND_PIXELS,
            output_format='JPEG',
        )

    def _clean_image(self, field_name, *, max_size, max_pixels, output_format):
        uploaded = self.cleaned_data.get(field_name)
        if not isinstance(uploaded, UploadedFile):
            return uploaded
        label = 'logo' if field_name == 'draft_logo' else 'background image'
        size_limit_mb = max_size // (1024 * 1024)
        if uploaded.size > max_size:
            raise ValidationError(f'The {label} must be {size_limit_mb} MB or smaller.')

        content = uploaded.read()
        if len(content) > max_size:
            raise ValidationError(f'The {label} must be {size_limit_mb} MB or smaller.')
        try:
            with Image.open(BytesIO(content)) as source:
                if source.format not in ('PNG', 'JPEG', 'WEBP'):
                    raise ValidationError('Upload a PNG, JPEG, or WEBP image.')
                if source.width * source.height > max_pixels:
                    raise ValidationError(f'The {label} dimensions are too large.')
                source.verify()
            with Image.open(BytesIO(content)) as source:
                source.thumbnail((2048, 2048), Image.Resampling.LANCZOS)
                output = BytesIO()
                if output_format == 'PNG':
                    source.convert('RGBA').save(output, format='PNG', optimize=True)
                    extension = 'png'
                else:
                    source.convert('RGB').save(output, format='JPEG', optimize=True, quality=85)
                    extension = 'jpg'
        except (Image.DecompressionBombError, OSError, UnidentifiedImageError, ValueError) as exc:
            raise ValidationError('The uploaded file is not a valid supported image.') from exc

        reencoded = output.getvalue()
        if len(reencoded) > max_size:
            raise ValidationError(f'The re-encoded {label} must be {size_limit_mb} MB or smaller.')
        return ContentFile(reencoded, name=f'{uuid.uuid4().hex}.{extension}')
