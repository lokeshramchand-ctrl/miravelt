import 'package:dio/dio.dart';
import 'package:flutter_secure_storage_platform_interface/flutter_secure_storage_platform_interface.dart';
import 'package:flutter_test/flutter_test.dart';

import 'package:miravelt/core/network/api_client.dart';
import 'package:miravelt/core/network/api_exception.dart';
import 'package:miravelt/core/network/auth_interceptor.dart';
import 'package:miravelt/core/storage/token_storage.dart';
import 'package:miravelt/features/statements/data/jobs_repository.dart';

import '../../support/fake_http_client_adapter.dart';
import '../../support/fake_secure_storage_platform.dart';

DioException _dioError(int status, Object? data) {
  final options = RequestOptions(path: '/x');
  return DioException(
    requestOptions: options,
    response: Response(requestOptions: options, statusCode: status, data: data),
    type: DioExceptionType.badResponse,
  );
}

Map<String, Object?> _job(String status, {int progress = 10}) => {
      'id': 'job1',
      'job_type': 'STATEMENT_PROCESSING',
      'resource_type': 'statement',
      'resource_id': 's1',
      'status': status,
      'progress_percent': progress,
      'created_at': '2026-08-13T00:00:00Z',
    };

void main() {
  group('apiExceptionFromDioError', () {
    test('reads the detail from the {"error": {"detail"}} envelope on 429 and 413', () {
      final lockout = apiExceptionFromDioError(_dioError(429, {
        'error': {'detail': 'Too many failed sign-in attempts.', 'request_id': 'abc'},
      }));
      expect(lockout, isA<ApiRateLimitException>());
      expect(lockout.message, 'Too many failed sign-in attempts.');

      final tooBig = apiExceptionFromDioError(_dioError(413, {
        'error': {'detail': 'PDF exceeds the 10 MB limit.'},
      }));
      expect(tooBig, isA<ApiPayloadTooLargeException>());
      expect(tooBig.message, 'PDF exceeds the 10 MB limit.');
    });

    test('still reads the flat slowapi 429 body', () {
      final e = apiExceptionFromDioError(_dioError(429, {'error': 'Rate limit exceeded: 10 per 1 minute'}));
      expect(e.message, 'Rate limit exceeded: 10 per 1 minute');
    });
  });

  group('AuthInterceptor refresh', () {
    late FakeHttpClientAdapter adapter;
    late FakeHttpClientAdapter refreshAdapter;
    late TokenStorage tokens;
    late ApiClient client;
    var expired = 0;

    setUp(() async {
      expired = 0;
      FlutterSecureStoragePlatform.instance = FakeSecureStoragePlatform();
      tokens = TokenStorage();
      await tokens.saveTokens(accessToken: 'old-access', refreshToken: 'old-refresh');
      adapter = FakeHttpClientAdapter();
      refreshAdapter = FakeHttpClientAdapter();
      client = ApiClient(baseUrl: 'https://test.invalid/', tokenStorage: tokens, onSessionExpired: () async => expired++);
      client.dio.httpClientAdapter = adapter;
      client.dio.interceptors.whereType<AuthInterceptor>().single.refreshDio.httpClientAdapter = refreshAdapter;
    });

    test('a server error during refresh keeps the session', () async {
      adapter.queue('GET', '/users/me', const FakeResponse(statusCode: 401, body: {'detail': 'expired'}));
      refreshAdapter.queue('POST', '/auth/refresh', const FakeResponse(statusCode: 503, body: {'detail': 'down'}));

      await expectLater(client.get('/users/me'), throwsA(isA<ApiException>()));
      expect(expired, 0);
      expect(await tokens.readRefreshToken(), 'old-refresh');
    });

    test('a rate-limited refresh (429) keeps the session', () async {
      adapter.queue('GET', '/users/me', const FakeResponse(statusCode: 401, body: {'detail': 'expired'}));
      refreshAdapter.queue('POST', '/auth/refresh', const FakeResponse(statusCode: 429, body: {'error': 'slow down'}));

      await expectLater(client.get('/users/me'), throwsA(isA<ApiException>()));
      expect(expired, 0);
      expect(await tokens.readRefreshToken(), 'old-refresh');
    });

    test('a rejected refresh token ends the session', () async {
      adapter.queue('GET', '/users/me', const FakeResponse(statusCode: 401, body: {'detail': 'expired'}));
      refreshAdapter.queue('POST', '/auth/refresh', const FakeResponse(statusCode: 401, body: {'detail': 'bad'}));

      await expectLater(client.get('/users/me'), throwsA(isA<ApiException>()));
      expect(expired, 1);
      expect(await tokens.readRefreshToken(), isNull);
    });

    test('a good refresh retries the original request', () async {
      adapter.queue('GET', '/users/me', const FakeResponse(statusCode: 401, body: {'detail': 'expired'}));
      refreshAdapter
        ..queue('POST', '/auth/refresh', const FakeResponse(statusCode: 200, body: {'access_token': 'new-a', 'refresh_token': 'new-r'}))
        ..queue('GET', '/users/me', const FakeResponse(statusCode: 200, body: {'ok': true}));

      final response = await client.get<Map<String, dynamic>>('/users/me');
      expect(response.data, {'ok': true});
      expect(await tokens.readAccessToken(), 'new-a');
      expect(expired, 0);
    });
  });

  group('JobsRepository.poll', () {
    late FakeHttpClientAdapter adapter;
    late JobsRepository repo;

    setUp(() {
      FlutterSecureStoragePlatform.instance = FakeSecureStoragePlatform();
      adapter = FakeHttpClientAdapter();
      final client = ApiClient(baseUrl: 'https://test.invalid/', tokenStorage: TokenStorage(), onSessionExpired: () async {});
      client.dio.httpClientAdapter = adapter;
      repo = JobsRepository(apiClient: client);
    });

    test('retries a 5xx poll and still reaches the terminal state', () async {
      adapter
        ..queue('GET', '/jobs/job1', const FakeResponse(statusCode: 503, body: {'detail': 'busy'}))
        ..queue('GET', '/jobs/job1', FakeResponse(statusCode: 200, body: _job('COMPLETED', progress: 100)));
      final jobs = await repo.poll('job1', interval: Duration.zero).toList();
      expect(jobs.single.progressPercent, 100);
    });

    test('retries a 401 (inconclusive refresh) but gives up after repeated ones', () async {
      for (var i = 0; i < 3; i++) {
        adapter.queue('GET', '/jobs/job1', const FakeResponse(statusCode: 401, body: {'detail': 'x'}));
      }
      adapter.queue('GET', '/jobs/job1', FakeResponse(statusCode: 200, body: _job('COMPLETED', progress: 100)));
      expect((await repo.poll('job1', interval: Duration.zero).toList()).single.progressPercent, 100);

      for (var i = 0; i < 6; i++) {
        adapter.queue('GET', '/jobs/job1', const FakeResponse(statusCode: 401, body: {'detail': 'x'}));
      }
      await expectLater(repo.poll('job1', interval: Duration.zero).toList(), throwsA(isA<ApiException>()));
    });

    test('a job that never finishes errors out at the deadline instead of spinning forever', () async {
      for (var i = 0; i < 50; i++) {
        adapter.queue('GET', '/jobs/job1', FakeResponse(statusCode: 200, body: _job('RUNNING')));
      }
      await expectLater(
        repo.poll('job1', interval: const Duration(milliseconds: 5), timeout: const Duration(milliseconds: 30)).toList(),
        throwsA(isA<ApiNetworkException>()),
      );
    });
  });
}
