import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:go_router/go_router.dart';
import 'package:url_launcher/url_launcher.dart';

import '../../../core/theme/app_colors.dart';
import '../../../core/theme/app_radius.dart';
import '../../../core/theme/app_spacing.dart';
import '../../../core/theme/app_typography.dart';
import '../../../shared/widgets/app_buttons.dart';
import '../../../shared/widgets/screen_back_header.dart';
import 'uploading_sheet.dart';

class RejectedScreen extends ConsumerWidget {
  const RejectedScreen({super.key, this.message});

  final String? message;

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    return Scaffold(
      backgroundColor: AppColors.bg,
      body: SafeArea(
        child: Padding(
          padding: const EdgeInsets.fromLTRB(AppSpacing.gutter, 16, AppSpacing.gutter, 28),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              ScreenBackHeader(
                
                centerTitle: 'Add statement',
                onBack: () => context.canPop() ? context.pop() : context.go('/shell/overview'),
              ),
              Expanded(
                child: SingleChildScrollView(
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.stretch,
                    children: [
                      const SizedBox(height: 8),
                      Container(
                        width: 52,
                        height: 52,
                        alignment: Alignment.center,
                        decoration: BoxDecoration(color: AppColors.roseTint, borderRadius: BorderRadius.circular(16)),
                        child: Text('!', style: AppTypography.titleSmall.copyWith(color: AppColors.rose)),
                      ),
                      const SizedBox(height: 18),
                      Text("This PDF isn't a Google Pay statement", style: AppTypography.title.copyWith(color: AppColors.text)),
                      const SizedBox(height: 10),
                      Text(
                        message ??
                            'We look for the "Transaction statement" header and UPI transaction IDs. This file has neither - it may be a bank statement or an invoice.',
                        style: AppTypography.bodySmall.copyWith(color: AppColors.textMuted, height: 1.55),
                      ),
                      const SizedBox(height: 22),
                      Container(
                        padding: const EdgeInsets.all(16),
                        decoration: BoxDecoration(color: AppColors.surface, border: Border.all(color: AppColors.hairline), borderRadius: BorderRadius.circular(AppRadius.card)),
                        child: Column(
                          crossAxisAlignment: CrossAxisAlignment.start,
                          children: [
                            Text('How to get the right file', style: AppTypography.captionStrong.copyWith(color: AppColors.textMuted)),
                            const SizedBox(height: 12),
                            _step('01', 'Google Pay → profile → Transaction statement'),
                            const SizedBox(height: 10),
                            _step('02', 'Choose a date range, tap Get statement'),
                            const SizedBox(height: 10),
                            _step('03', 'Share the PDF straight into Miravelt'),
                          ],
                        ),
                      ),
                      const SizedBox(height: 18),
                      Row(
                        children: [
                          Container(width: 5, height: 5, decoration: BoxDecoration(color: AppColors.textFaint, shape: BoxShape.circle)),
                          const SizedBox(width: 8),
                          Expanded(
                            child: Text('Nothing was saved. Your other periods are untouched.', style: AppTypography.captionStrong.copyWith(color: AppColors.textMuted)),
                          ),
                        ],
                      ),
                    ],
                  ),
                ),
              ),
              const SizedBox(height: 18),
              PrimaryPillButton(
                label: 'Choose a different file',
                onPressed: () async {
                  context.pop();
                  await startUploadFlow(context, ref);
                },
              ),
              const SizedBox(height: 12),
              SecondaryPillButton(
                label: 'Open Google Pay',
                foreground: AppColors.text,
                borderColor: AppColors.hairline,
                onPressed: () => launchUrl(Uri.parse('https://pay.google.com'), mode: LaunchMode.externalApplication),
              ),
            ],
          ),
        ),
      ),
    );
  }

  Widget _step(String number, String text) {
    return Row(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Text(number, style: AppTypography.overline.copyWith(color: AppColors.accentDim)),
        const SizedBox(width: 10),
        Expanded(child: Text(text, style: AppTypography.caption.copyWith(color: AppColors.text))),
      ],
    );
  }
}
