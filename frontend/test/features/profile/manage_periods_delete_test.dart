import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_secure_storage_platform_interface/flutter_secure_storage_platform_interface.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:google_fonts/google_fonts.dart';

import 'package:miravelt/core/network/api_client.dart';
import 'package:miravelt/core/providers/core_providers.dart';
import 'package:miravelt/core/storage/token_storage.dart';
import 'package:miravelt/features/profile/presentation/manage_periods_screen.dart';
import 'package:miravelt/features/statements/domain/statement.dart';
import 'package:miravelt/features/statements/presentation/period_providers.dart';

import '../../support/fake_http_client_adapter.dart';
import '../../support/fake_secure_storage_platform.dart';

void main() {
  GoogleFonts.config.allowRuntimeFetching = false;

  late FakeHttpClientAdapter adapter;

  final period = Statement.fromJson({
    'id': 's1',
    'original_filename': 'gpay_statement.pdf',
    'file_size_bytes': 1000,
    'period_start': '2026-01-01T00:00:00Z',
    'period_end': '2026-06-30T00:00:00Z',
    'transaction_count': 12,
    'processing_status': 'PROCESSING',
    'analytics_version': '1',
    'uploaded_at': '2026-07-01T00:00:00Z',
  });

  setUp(() {
    FlutterSecureStoragePlatform.instance = FakeSecureStoragePlatform();
    adapter = FakeHttpClientAdapter();
  });

  Future<void> pumpScreen(WidgetTester tester) async {
    final client = ApiClient(baseUrl: 'https://test.invalid/', tokenStorage: TokenStorage(), onSessionExpired: () async {});
    client.dio.httpClientAdapter = adapter;
    await tester.pumpWidget(ProviderScope(
      overrides: [
        apiClientProvider.overrideWithValue(client),
        periodsProvider.overrideWith((ref) async => [period]),
      ],
      child: const MaterialApp(home: ManagePeriodsScreen()),
    ));
    await tester.pumpAndSettle();
  }

  Future<void> confirmDelete(WidgetTester tester) async {
    await tester.tap(find.byIcon(Icons.delete_outline_rounded));
    await tester.pumpAndSettle();
    await tester.tap(find.text('Delete').last);
    await tester.pump();
    await tester.pump(const Duration(milliseconds: 100));
  }

  testWidgets('deleting a statement that is still processing shows the backend message and recovers', (tester) async {
    adapter.queue('DELETE', '/statements/s1', const FakeResponse(statusCode: 409, body: {
      'error': {'detail': 'Statement is still processing'},
    }));
    await pumpScreen(tester);
    await confirmDelete(tester);

    expect(find.text('Statement is still processing'), findsOneWidget);
    // The tile is usable again, not stuck on its spinner.
    expect(find.byIcon(Icons.delete_outline_rounded), findsOneWidget);
    expect(find.byType(CircularProgressIndicator), findsNothing);
  });

  testWidgets('a successful delete confirms with a snackbar', (tester) async {
    adapter.queue('DELETE', '/statements/s1', const FakeResponse(statusCode: 204));
    await pumpScreen(tester);
    await confirmDelete(tester);

    expect(find.text('gpay_statement.pdf deleted'), findsOneWidget);
  });
}
