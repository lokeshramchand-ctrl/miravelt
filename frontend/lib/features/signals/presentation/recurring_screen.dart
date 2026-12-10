import 'package:flutter/material.dart';
import 'package:flutter_animate/flutter_animate.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../../../core/theme/app_colors.dart';
import '../../../core/theme/app_radius.dart';
import '../../../core/theme/app_spacing.dart';
import '../../../core/theme/app_typography.dart';
import '../../../core/utils/formatters.dart';
import '../../../shared/widgets/avatar_chip.dart';
import '../../../shared/widgets/empty_state.dart';
import '../../../shared/widgets/error_retry.dart';
import '../../../shared/widgets/regularity_strip.dart';
import '../../../shared/widgets/screen_back_header.dart';
import '../../statements/domain/statement_analytics.dart';
import '../../statements/presentation/period_providers.dart';
import '../../../core/theme/motion.dart';

class RecurringScreen extends ConsumerWidget {
  const RecurringScreen({super.key});

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final analyticsAsync = ref.watch(currentPeriodAnalyticsProvider);

    return Scaffold(
      backgroundColor: AppColors.bg,
      body: SafeArea(
        child: analyticsAsync.when(
          loading: () => Center(child: CircularProgressIndicator(color: AppColors.accent)),
          error: (e, _) => ErrorRetry(onRetry: () => ref.invalidate(currentPeriodAnalyticsProvider), message: 'Could not load recurring payments.'),
          data: (analytics) {
            final payments = [...?analytics?.recurringPayments]..sort((a, b) => b.estimatedMonthlyCost.compareTo(a.estimatedMonthlyCost));
            final totalMonthly = payments.fold<double>(0, (sum, p) => sum + p.estimatedMonthlyCost);
            final shareOfOutflow = (analytics == null || analytics.totalSpend == 0) ? 0 : (totalMonthly / analytics.totalSpend * 100);
            final avgRegularity = payments.isEmpty ? 0 : (payments.fold<double>(0, (s, p) => s + p.periodicityScore) / payments.length * 100);

            return ListView(
              children: [
                Container(
                  color: AppColors.bg,
                  padding: const EdgeInsets.fromLTRB(AppSpacing.gutter, 6, AppSpacing.gutter, 26),
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      const ScreenBackHeader(title: 'Recurring'),
                      const SizedBox(height: 14),
                      Text('Committed every month', style: AppTypography.captionStrong.copyWith(color: AppColors.textMuted)),
                      const SizedBox(height: 4),
                      Text(formatCurrency(totalMonthly), style: AppTypography.amountHero.copyWith(color: AppColors.text)),
                      const SizedBox(height: 20),
                      Row(
                        children: [
                          _stat('Detected', '${payments.length}'),
                          _stat('Share of outflow', '${shareOfOutflow.round()}%'),
                          _stat('Avg regularity', '${avgRegularity.round()}%', color: AppColors.amber),
                        ],
                      ),
                    ],
                  ),
                ),
                Padding(
                  padding: const EdgeInsets.all(AppSpacing.gutter),
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      if (payments.isEmpty)
                        const EmptyState(
                          icon: Icons.repeat_rounded,
                          title: 'No recurring payments detected yet',
                          subtitle: 'Miravelt looks for merchants you pay on a regular cadence within this period.',
                        )
                      else
                        for (var i = 0; i < payments.length; i++) ...[
                          _SubscriptionCard(payment: payments[i], entranceDelayMs: i.clamp(0, 6) * 50),
                          const SizedBox(height: 12),
                        ],
                      const SizedBox(height: 8),
                      Text(
                        'Detected from payment regularity in your statements - no bank connection, no card access.',
                        textAlign: TextAlign.center,
                        style: AppTypography.caption.copyWith(color: AppColors.textFaint),
                      ),
                    ],
                  ),
                ),
              ],
            );
          },
        ),
      ),
    );
  }

  Widget _stat(String label, String value, {Color? color}) {
    return Expanded(
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Text(label, style: AppTypography.captionStrong.copyWith(color: AppColors.textMuted)),
          const SizedBox(height: 4),
          Text(value, style: AppTypography.amountSmall.copyWith(color: color ?? AppColors.text)),
        ],
      ),
    );
  }
}

class _SubscriptionCard extends StatelessWidget {
  const _SubscriptionCard({required this.payment, this.entranceDelayMs = 0});
  final RecurringPaymentEntry payment;
  final int entranceDelayMs;

  @override
  Widget build(BuildContext context) {
    final color = AppColors.violet;
    final filledSegments = (payment.periodicityScore.clamp(0, 1) * 7).round();
    final states = [
      for (var i = 0; i < 7; i++) i < filledSegments ? RegularitySegmentState.paid : RegularitySegmentState.upcoming,
    ];

    final card = Container(
      padding: const EdgeInsets.all(16),
      decoration: BoxDecoration(color: AppColors.surface, border: Border.all(color: AppColors.hairline), borderRadius: BorderRadius.circular(AppRadius.card)),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Row(
            children: [
              AvatarChip(
                initials: payment.merchant.isNotEmpty ? payment.merchant[0].toUpperCase() : '?',
                size: 40,
                radius: 12,
                backgroundColor: color.withValues(alpha: 0.16),
                foregroundColor: color,
              ),
              const SizedBox(width: 12),
              Expanded(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  mainAxisSize: MainAxisSize.min,
                  children: [
                    Text(payment.merchant, style: AppTypography.label.copyWith(color: AppColors.text)),
                    Text('${payment.occurrences} occurrences this period', style: AppTypography.caption.copyWith(color: AppColors.textFaint)),
                  ],
                ),
              ),
              Column(
                crossAxisAlignment: CrossAxisAlignment.end,
                children: [
                  Text(formatCurrency(payment.estimatedMonthlyCost), style: AppTypography.amount.copyWith(color: AppColors.text)),
                  Text('per month', style: AppTypography.captionStrong.copyWith(color: AppColors.textMuted)),
                ],
              ),
            ],
          ),
          const SizedBox(height: 14),
          RegularityStrip(
            states: states,
            color: color,
            startLabel: '',
            endLabel: '',
            centerLabel: '${(payment.periodicityScore * 100).round()}% regular',
          ),
        ],
      ),
    );

    return card
        .animateIn(context, delay: entranceDelayMs.ms)
        .fadeIn(duration: 240.ms)
        .moveY(begin: 6, end: 0, duration: 240.ms, curve: Curves.easeOut);
  }
}
