import 'package:material_ui/material_ui.dart';
import 'package:google_fonts/google_fonts.dart';
import '../../../../app/app_theme.dart';
import '../../../../core/theme/design_tokens.dart';
import '../../data/models/hotel_option.dart';

/// Displays a list of hotel options that arrive after the user approves
/// the itinerary. Each option has a select button matching BookingCard style.
class HotelOptionsList extends StatelessWidget {
  final HotelOptionsPayload payload;
  final void Function(HotelOption hotel)? onSelectHotel;

  const HotelOptionsList({
    super.key,
    required this.payload,
    this.onSelectHotel,
  });

  @override
  Widget build(BuildContext context) {
    final tm = context.tm;

    return Container(
      width: double.infinity,
      margin: const EdgeInsets.symmetric(vertical: Spacing.sm),
      decoration: BoxDecoration(
        color: tm.brandWhite,
        borderRadius: BorderRadius.circular(RadiusTokens.xl4),
        border: Border.all(color: tm.borderLight),
        boxShadow: [
          BoxShadow(
            color: tm.deepNavy.withValues(alpha: 0.06),
            blurRadius: 16,
            offset: const Offset(0, 4),
          ),
        ],
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          // ── Premium Header ───────────────────────────
          Container(
            padding: const EdgeInsets.fromLTRB(Spacing.xl4, Spacing.xl4, Spacing.xl4, Spacing.xl3),
            child: Row(
              children: [
                Container(
                  padding: const EdgeInsets.all(Spacing.md),
                  decoration: BoxDecoration(
                    gradient: const LinearGradient(
                      colors: [Color(0xFF0F172A), Color(0xFF1E3A8A)],
                      begin: Alignment.topLeft,
                      end: Alignment.bottomRight,
                    ),
                    borderRadius: BorderRadius.circular(RadiusTokens.xl),
                    border: Border.all(color: tm.sapphire.withValues(alpha: 0.3), width: 0.5),
                  ),
                  child: Icon(Icons.hotel_rounded, color: tm.sapphireLight, size: 22),
                ),
                const SizedBox(width: Spacing.xl2),
                Expanded(
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Text(
                        'Where to Stay',
                        style: GoogleFonts.inter(fontSize: 18, fontWeight: FontWeight.w700, color: tm.textPrimary, letterSpacing: -0.3),
                      ),
                      Text(
                        _headerInfo,
                        style: GoogleFonts.inter(fontSize: 13, color: tm.textTertiary, fontWeight: FontWeight.w500),
                      ),
                    ],
                  ),
                ),
              ],
            ),
          ),

          // ── Premium Hotel Option Cards ────────────────
          ...List.generate(payload.options.length, (i) {
            return _HotelOptionCard(
              hotel: payload.options[i],
              number: i + 1,
              onSelect: onSelectHotel != null
                  ? () => onSelectHotel!(payload.options[i])
                  : null,
            );
          }),

          const SizedBox(height: Spacing.xl),
        ],
      ),
    );
  }

  String get _headerInfo {
    final parts = <String>[];
    if (payload.preferenceLabel.isNotEmpty) {
      parts.add('${payload.preferenceLabel} preference');
    }
    parts.add('${payload.options.length} option${payload.options.length > 1 ? 's' : ''}');
    return parts.join(' \u00b7 ');
  }
}

class _HotelOptionCard extends StatelessWidget {
  final HotelOption hotel;
  final int number;
  final VoidCallback? onSelect;

  const _HotelOptionCard({
    required this.hotel,
    required this.number,
    this.onSelect,
  });

  @override
  Widget build(BuildContext context) {
    final tm = context.tm;
    return Padding(
      padding: const EdgeInsets.symmetric(horizontal: Spacing.xl4),
      child: Padding(
        padding: const EdgeInsets.only(bottom: Spacing.sm),
        child: Container(
          padding: const EdgeInsets.all(Spacing.xl3),
          decoration: BoxDecoration(
            color: tm.surface,
            borderRadius: BorderRadius.circular(RadiusTokens.xl3),
            border: Border.all(color: tm.borderLight),
          ),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              // ── Top row: badge + name + star rating ──
              Row(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  // Gold number badge
                  Container(
                    width: 28,
                    height: 28,
                    decoration: BoxDecoration(
                      gradient: const LinearGradient(
                        colors: [Color(0xFF0F172A), Color(0xFF1E3A8A)],
                        begin: Alignment.topLeft,
                        end: Alignment.bottomRight,
                      ),
                      borderRadius: BorderRadius.circular(RadiusTokens.md),
                      border: Border.all(color: tm.sapphire.withValues(alpha: 0.3), width: 0.5),
                    ),
                    alignment: Alignment.center,
                    child: Text(
                      '$number',
                      style: GoogleFonts.inter(color: tm.sapphireLight, fontSize: 13, fontWeight: FontWeight.w800),
                    ),
                  ),
                  const SizedBox(width: Spacing.lg),
                  // Name
                  Expanded(
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Text(
                          hotel.name,
                          style: GoogleFonts.inter(fontSize: 15, fontWeight: FontWeight.w700, color: tm.textPrimary),
                          maxLines: 2,
                          overflow: TextOverflow.ellipsis,
                        ),
                        // Star rating — show star count label (e.g. "5-star")
                        if (_starCount > 0) ...[
                          const SizedBox(height: Spacing.xxs),
                          Row(
                            children: [
                              ...List.generate(_starCount, (i) =>
                                Icon(Icons.star_rounded, size: 14, color: Colors.amber),
                              ),
                              const SizedBox(width: Spacing.xs),
                              Text(
                                '$_starCount-star',
                                style: GoogleFonts.inter(fontSize: 11, color: tm.textTertiary, fontWeight: FontWeight.w500),
                              ),
                            ],
                          ),
                        ],
                      ],
                    ),
                  ),
                ],
              ),

              const SizedBox(height: Spacing.sm),

              // ── sapphire-accented Type + Sub-category + Price + Distance ────
              Wrap(
                spacing: Spacing.sm,
                runSpacing: Spacing.xs,
                children: [
                  if (hotel.accommodationType.isNotEmpty)
                    _accentChip(tm, hotel.accommodationType, Icons.home_outlined),
                  if (hotel.subCategory.isNotEmpty)
                    _accentChip(tm, hotel.subCategory, Icons.category_outlined),
                  if (hotel.pricePerNight != null)
                    _accentChip(
                      tm,
                      '${_formatPrice(hotel.pricePerNight!)}${hotel.currency != null ? ' ${hotel.currency}' : ''}/night',
                      Icons.attach_money,
                    ),
                  if (hotel.distanceFromCenter != null)
                    _accentChip(
                      tm,
                      '${hotel.distanceFromCenter!.toStringAsFixed(1)} km',
                      Icons.location_on_outlined,
                    ),
                  if (hotel.address != null && hotel.address!.isNotEmpty)
                    _accentChip(
                      tm,
                      hotel.address!.length > 40
                          ? '${hotel.address!.substring(0, 40)}...'
                          : hotel.address!,
                      Icons.pin_drop_outlined,
                    ),
                ],
              ),

              // ── Description ──────────────────────────────
              if (hotel.description.isNotEmpty) ...[
                const SizedBox(height: Spacing.sm),
                Text(
                  hotel.description,
                  style: GoogleFonts.inter(fontSize: 12, color: tm.textSecondary, height: 1.4),
                  maxLines: 2,
                  overflow: TextOverflow.ellipsis,
                ),
              ],

              // ── sapphire-accented Amenities ───────────────────
              if (hotel.amenities.isNotEmpty) ...[
                const SizedBox(height: Spacing.sm),
                Wrap(
                  spacing: Spacing.xs,
                  runSpacing: Spacing.xs,
                  children: hotel.amenities.take(5).map((amenity) {
                    return Container(
                      padding: const EdgeInsets.symmetric(horizontal: Spacing.md, vertical: Spacing.xxs),
                      decoration: BoxDecoration(
                        color: tm.sapphire.withValues(alpha: 0.06),
                        borderRadius: BorderRadius.circular(RadiusTokens.sm),
                        border: Border.all(color: tm.sapphire.withValues(alpha: 0.12)),
                      ),
                      child: Text(
                        amenity,
                        style: GoogleFonts.inter(fontSize: 10, color: tm.sapphire, fontWeight: FontWeight.w500),
                      ),
                    );
                  }).toList(),
                ),
              ],

              // ── Gold Select button ────────────────────────
              if (onSelect != null) ...[
                const SizedBox(height: Spacing.md),
                SizedBox(
                  width: double.infinity,
                  child: ElevatedButton.icon(
                    onPressed: onSelect,
                    icon: Icon(Icons.check_circle_outline, size: 18, color: tm.sapphireLight),
                    label: Text(
                      'Select Hotel $number',
                      style: GoogleFonts.inter(fontSize: 14, fontWeight: FontWeight.w700),
                    ),
                    style: ElevatedButton.styleFrom(
                      backgroundColor: tm.deepNavy,
                      foregroundColor: tm.brandWhite,
                      padding: const EdgeInsets.symmetric(vertical: Spacing.xl),
                      shape: RoundedRectangleBorder(
                        borderRadius: BorderRadius.circular(RadiusTokens.md),
                        side: BorderSide(color: tm.sapphire.withValues(alpha: 0.3), width: 0.5),
                      ),
                      elevation: 0,
                    ),
                  ),
                ),
              ],
            ],
          ),
        ),
      ),
    );
  }

  Widget _accentChip(TourMateColors tm, String label, IconData icon) {
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: Spacing.md, vertical: Spacing.xs),
      decoration: BoxDecoration(
        color: tm.sapphire.withValues(alpha: 0.08),
        borderRadius: BorderRadius.circular(RadiusTokens.md),
        border: Border.all(color: tm.sapphire.withValues(alpha: 0.2)),
      ),
      child: Row(
        mainAxisSize: MainAxisSize.min,
        children: [
          Icon(icon, size: 11, color: tm.sapphire),
          const SizedBox(width: Spacing.xs),
          Text(
            label,
            style: GoogleFonts.inter(fontSize: 11, color: tm.sapphire, fontWeight: FontWeight.w600),
          ),
        ],
      ),
    );
  }

  int get _starCount {
    if (hotel.rating == null) return 0;
    return hotel.rating!.round().clamp(0, 5);
  }

  String _formatPrice(double price) {
    if (price == price.roundToDouble()) {
      return '\$${price.toInt()}';
    }
    return '\$${price.toStringAsFixed(2)}';
  }
}
