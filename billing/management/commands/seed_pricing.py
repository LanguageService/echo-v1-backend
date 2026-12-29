from django.core.management.base import BaseCommand
from billing.models import PricingConfig
from decimal import Decimal

class Command(BaseCommand):
    help = 'Seeds the database with the agreed upon pricing rates for ECHO UI and API.'

    def handle(self, *args, **options):
        # Define the exact pricing provided by the user
        pricing_data = [
            # UI (Consumer)
            {'channel': 'UI', 'translation_type': 'STS', 'cost_per_unit': '0.05'},
            {'channel': 'UI', 'translation_type': 'STT', 'cost_per_unit': '0.02'},
            {'channel': 'UI', 'translation_type': 'TTT', 'cost_per_unit': '1.00'},
            {'channel': 'UI', 'translation_type': 'TTS', 'cost_per_unit': '0.01'},
            # Documents & e-books: per 1,000 source characters (same rate as TTT per million)
            {'channel': 'UI', 'translation_type': 'DOC', 'cost_per_unit': '0.001', 'unit_name': '1k_chars'},
            # Images (read text + translate): per image
            {'channel': 'UI', 'translation_type': 'IMG', 'cost_per_unit': '0.01', 'unit_name': 'image'},
            # Translated image (the picture redrawn with the translation): per image
            {'channel': 'UI', 'translation_type': 'IMGT', 'cost_per_unit': '0.30', 'unit_name': 'image'},
            
            # API (Developer)
            {'channel': 'API', 'translation_type': 'STS', 'cost_per_unit': '0.08'},
            {'channel': 'API', 'translation_type': 'STT', 'cost_per_unit': '0.03'},
            {'channel': 'API', 'translation_type': 'TTT', 'cost_per_unit': '1.50'},
            {'channel': 'API', 'translation_type': 'TTS', 'cost_per_unit': '0.015'},
            {'channel': 'API', 'translation_type': 'DOC', 'cost_per_unit': '0.0015', 'unit_name': '1k_chars'},
            {'channel': 'API', 'translation_type': 'IMG', 'cost_per_unit': '0.015', 'unit_name': 'image'},
            {'channel': 'API', 'translation_type': 'IMGT', 'cost_per_unit': '0.30', 'unit_name': 'image'},
        ]

        count = 0
        for config in pricing_data:
            obj, created = PricingConfig.objects.update_or_create(
                channel=config['channel'],
                translation_type=config['translation_type'],
                defaults={'cost_per_unit': Decimal(config['cost_per_unit']),
                          **({'unit_name': config['unit_name']} if 'unit_name' in config else {})}
            )
            action = "Created" if created else "Updated"
            self.stdout.write(self.style.SUCCESS(f"{action}: {obj.channel} - {obj.translation_type} = ${obj.cost_per_unit}"))
            count += 1
            
        self.stdout.write(self.style.SUCCESS(f"Successfully processed {count} pricing configurations."))
