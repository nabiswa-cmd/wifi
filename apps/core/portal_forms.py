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
        )
        widgets = {
            'draft_payment_instructions': forms.Textarea(attrs={'rows': 3}),
            'draft_terms': forms.Textarea(attrs={'rows': 4}),
            'draft_support_info': forms.Textarea(attrs={'rows': 3}),
        }
        labels = {
            'draft_business_name': 'Business or ISP name',
            'draft_location': 'Business location',
        }
        help_texts = {
            'draft_logo': 'PNG, JPEG, or WEBP; maximum 2 MB. Images are re-encoded to remove metadata.',
            'draft_business_name': 'Shown on your tenant portal and footer. You can update it later.',
        }

    def clean_draft_primary_color(self):
        color = self.cleaned_data['draft_primary_color']
        if not re.fullmatch(r'#[0-9A-Fa-f]{6}', color):
            raise ValidationError('Enter a six-digit hex color, such as #0B5D58.')
        return color.upper()

    def clean_draft_logo(self):
        uploaded = self.cleaned_data.get('draft_logo')
        if not isinstance(uploaded, UploadedFile):
            return uploaded
        if uploaded.size > MAX_PORTAL_LOGO_SIZE:
            raise ValidationError('The logo must be 2 MB or smaller.')

        content = uploaded.read()
        if len(content) > MAX_PORTAL_LOGO_SIZE:
            raise ValidationError('The logo must be 2 MB or smaller.')
        try:
            with Image.open(BytesIO(content)) as source:
                if source.format not in ('PNG', 'JPEG', 'WEBP'):
                    raise ValidationError('Upload a PNG, JPEG, or WEBP image.')
                if source.width * source.height > MAX_PORTAL_LOGO_PIXELS:
                    raise ValidationError('The logo dimensions are too large.')
                source.verify()
            with Image.open(BytesIO(content)) as source:
                source.thumbnail((2048, 2048), Image.Resampling.LANCZOS)
                normalized = source.convert('RGBA')
                output = BytesIO()
                normalized.save(output, format='PNG', optimize=True)
        except (Image.DecompressionBombError, OSError, UnidentifiedImageError, ValueError) as exc:
            raise ValidationError('The uploaded file is not a valid supported image.') from exc

        reencoded = output.getvalue()
        if len(reencoded) > MAX_PORTAL_LOGO_SIZE:
            raise ValidationError('The re-encoded logo must be 2 MB or smaller.')
        return ContentFile(reencoded, name=f'{uuid.uuid4().hex}.png')
