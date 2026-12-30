require "json"
require "sinatra"

get "/" do
  content_type :json
  JSON.generate(text: "hello from ruby")
end
