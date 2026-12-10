import 'package:flutter/material.dart';
import 'package:flutter_animate/flutter_animate.dart';

import '../../core/theme/app_colors.dart';
import '../../core/theme/app_shadows.dart';
import '../../core/theme/app_radius.dart';
import '../../core/theme/app_typography.dart';
import '../../features/statements/domain/insight.dart';
import 'app_buttons.dart';

enum SignalKind { watch, good, context }

extension SignalKindFromSeverity on InsightSeverity {
  SignalKind get signalKind => switch (this) {
        InsightSeverity.warning => SignalKind.watch,
        InsightSeverity.positive => SignalKind.good,
        InsightSeverity.info => SignalKind.context,
      };
}

/// A typed insight card: kind icon tile, kind + humanized type, the message,
/// optional evidence and action. Used on Overview (preview) and Signals.
class SignalCard extends StatelessWidget {
  const SignalCard({
    super.key,
    required this.kind,
    required this.subtype,
    required this.body,
    this.evidence,
    this.ctaLabel,
    this.onCta,
    this.entranceDelayMs = 0,
  });

  final SignalKind kind;
  final String subtype;
  final String body;
  final String? evidence;
  final String? ctaLabel;
  final VoidCallback? onCta;
  final int entranceDelayMs;

  (Color tint, Color ink, String label, IconData icon) get _style => switch (kind) {
        SignalKind.watch => (AppColors.amberTint, AppColors.amber, 'Watch', Icons.trending_up_rounded),
        SignalKind.good => (AppColors.accentTint, AppColors.accent, 'Good news', Icons.savings_outlined),
        SignalKind.context => (AppColors.skyTint, AppColors.sky, 'Context', Icons.lightbulb_outline_rounded),
      };

  /// Backend insight types arrive as `category_spike`; show "Category spike".
  static String humanize(String type) {
    final words = type.replaceAll(RegExp(r'[_\-]+'), ' ').trim().toLowerCase();
    return words.isEmpty ? '' : words[0].toUpperCase() + words.substring(1);
  }

  @override
  Widget build(BuildContext context) {
    final (tint, ink, label, icon) = _style;
    final subtitle = humanize(subtype);
    final card = Container(
      padding: const EdgeInsets.fromLTRB(16, 16, 16, 14),
      decoration: BoxDecoration(
        color: AppColors.surface,
        border: Border.all(color: AppColors.hairline),
        borderRadius: BorderRadius.circular(AppRadius.card),
        boxShadow: AppShadows.card,
      ),
      child: Row(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Container(
            width: 40,
            height: 40,
            alignment: Alignment.center,
            decoration: BoxDecoration(color: tint, borderRadius: BorderRadius.circular(AppRadius.field)),
            child: Icon(icon, size: 21, color: ink),
          ),
          const SizedBox(width: 14),
          Expanded(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text.rich(
                  TextSpan(children: [
                    TextSpan(text: label, style: AppTypography.captionStrong.copyWith(color: ink)),
                    if (subtitle.isNotEmpty) TextSpan(text: '  ·  $subtitle', style: AppTypography.caption.copyWith(color: AppColors.textFaint)),
                  ]),
                  maxLines: 1,
                  overflow: TextOverflow.ellipsis,
                ),
                const SizedBox(height: 4),
                Text(body, style: AppTypography.body.copyWith(color: AppColors.text, fontWeight: FontWeight.w600)),
                if (evidence != null) ...[
                  const SizedBox(height: 8),
                  Text(evidence!, style: AppTypography.caption.copyWith(color: AppColors.textMuted)),
                ],
                if (ctaLabel != null && onCta != null)
                  Padding(
                    padding: const EdgeInsets.only(top: 2),
                    child: TextActionLink(label: '$ctaLabel  →', onPressed: onCta!, color: AppColors.accentDim),
                  ),
              ],
            ),
          ),
        ],
      ),
    );

    return card
        .animate(delay: entranceDelayMs.ms)
        .fadeIn(duration: 240.ms)
        .moveY(begin: 6, end: 0, duration: 240.ms, curve: Curves.easeOut);
  }
}
